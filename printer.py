"""Talks to a Bambu Lab printer over the local network, with its access code: its state,
its camera's stills, the job's file, and a few commands. Standard library only.

Three of the printer's services are used, all over TLS, as user "bblp" with the access
code:

- MQTT on port 8883. The printer reports its state there, at first in full and then only
  what changes, and takes commands. With Developer Mode off, its firmware refuses commands
  that aren't signed by Bambu's own software, so pausing needs Developer Mode.
- The camera on port 6000 (the P1 and A1 series): a JPEG every second or two. A P1S serves
  two connections at once, and doesn't answer a third until one of them ends.
- FTP on port 990, where the job's file is.

The printer's certificate must be signed by Bambu Lab and made out to the serial number in
the settings, so the access code goes to no other device.
"""
import copy
import ftplib
import io
import json
import math
import re
import socket
import ssl
import struct
import threading
import time
import uuid
import zipfile
from pathlib import Path
from xml.etree import ElementTree

USER = "bblp"
CA = Path(__file__).resolve().parent / "certs" / "bambu-ca.pem"
CONNECT = 10  # s to wait for a connection
KEEPALIVE = 30  # s without a word before asking the printer whether it is there
RETRY = 2, 30  # s between attempts to connect: at first, and at most
TICK = 0.05  # s between looks for a command to send
FIRST = 15  # s to wait for the first state or the first still
FRESH = 20  # s: an older still isn't handed out
UNUSED = 60  # s without a request before the camera's connection is closed
REPLY = 5  # s to wait for a command to go out, and for its answer
LASTS = 10  # s: an error code gone sooner was no error (canceling a print gives one)
PORTS = dict(reports=8883, camera=6000, files=990)
SIGNED = 0x20000000, 0x10  # bits of "fun" and "flag3": commands must be signed
INFO = 4  # a health message's lowest severity: for information only
BIGGEST = 4 << 20  # bytes: more than any still


def merge_ams(old, update):
    """Merge partial AMS reports, including the lists keyed by unit and tray ID."""
    if not isinstance(update, dict):
        return update
    result = dict(old) if isinstance(old, dict) else {}
    for key, value in update.items():
        if key in ("ams", "tray") and isinstance(value, list):
            if not value:
                result[key] = []
                continue
            items = {str(item["id"]): item for item in (result.get(key) or [])
                     if isinstance(item, dict) and "id" in item}
            for item in value:
                if isinstance(item, dict) and "id" in item:
                    ident = str(item["id"])
                    items[ident] = merge_ams(items.get(ident, {}), item)
            result[key] = list(items.values())
        elif isinstance(value, dict):
            result[key] = merge_ams(result.get(key), value)
        else:
            result[key] = value
    # Presence bits are authoritative even when the update omits the removed unit/tray.
    if "ams_exist_bits" in update and isinstance(result.get("ams"), list):
        try:
            mask = int(str(update["ams_exist_bits"]), 16)
        except (TypeError, ValueError):
            pass
        else:
            result["ams"] = [item for item in result["ams"] if str(item.get("id", "")).isdigit()
                             and mask & (1 << int(item["id"]))]
    if "tray_exist_bits" in update and isinstance(result.get("ams"), list):
        try:
            mask = int(str(update["tray_exist_bits"]), 16)
        except (TypeError, ValueError):
            pass
        else:
            for unit in result["ams"]:
                if str(unit.get("id", "")).isdigit() and isinstance(unit.get("tray"), list):
                    unit["tray"] = [tray for tray in unit["tray"]
                                    if str(tray.get("id", "")).isdigit()
                                    and mask & (1 << (4 * int(unit["id"]) + int(tray["id"])))]
    return result


def number(value, low=None, high=None):
    """A finite reported number in range, or None when unavailable."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) and (low is None or n >= low) and (high is None or n <= high) else None


def ams_details(s):
    """Connected AMS readings and the loaded filament, when reported."""
    ams = s.get("ams") if isinstance(s.get("ams"), dict) else {}
    units = []
    for unit in ams.get("ams") or []:
        if not isinstance(unit, dict) or not str(unit.get("id", "")).isdigit():
            continue
        humidity = number(unit.get("humidity_raw"), 0, 100)
        level = number(unit.get("humidity"), 1, 5)
        if level is not None and not level.is_integer():
            level = None
        units.append(dict(id=int(unit["id"]), temperature=number(unit.get("temp"), 0),
                          humidity=humidity, humidity_level=level if humidity is None else None))
    active = number(ams.get("tray_now"), 0, 254)
    filament = None
    if active is not None and active.is_integer():
        active = int(active)
        if active == 254:
            tray, label = s.get("vt_tray") or {}, "External spool"
        elif active < 16:
            unit_id, tray_id = divmod(active, 4)
            unit = next((u for u in ams.get("ams") or [] if isinstance(u, dict)
                         and str(u.get("id")) == str(unit_id)), {})
            tray = next((t for t in unit.get("tray") or [] if isinstance(t, dict)
                         and str(t.get("id")) == str(tray_id)), {})
            label = f"AMS {unit_id + 1}, slot {tray_id + 1}"
        else:
            tray, label = None, None
        if isinstance(tray, dict) and (active == 254 or unit):
            color = tray.get("tray_color")
            color = f"#{color[:6]}" if isinstance(color, str) and re.fullmatch(
                r"[0-9a-fA-F]{6}([0-9a-fA-F]{2})?", color) else None
            # Some printers report zero when tracking is disabled.
            remain = number(tray.get("remain"), 1, 100)
            filament = dict(source=label, material=tray.get("tray_type") or None,
                            color=color, remaining=remain)
    return units, filament


class Refused(OSError):
    """The printer is there, but turned down the access code or a command."""


def context(ca):
    """TLS settings that accept only printers made by Bambu Lab."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(ca)
    ctx.check_hostname = False  # the name is the serial number: see check()
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT  # Bambu's CA lacks an extension
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2  # some firmware hangs on 1.3
    return ctx


def check(sock, serial):
    """Make sure that a connection's certificate is made out to the serial number."""
    names = [v for part in sock.getpeercert()["subject"] for k, v in part if k == "commonName"]
    if serial not in names:
        sock.close()
        raise Refused(f"the printer there has the serial number {', '.join(names)}, "
                      f"not the one in the settings")


class Service(threading.Thread):
    """A connection that is kept up until close()."""

    def __init__(self, printer, port):
        super().__init__(daemon=True)
        self.printer, self.port = printer, printer.ports[port]
        self.over, self.error = threading.Event(), None  # error: why it isn't connected

    def run(self):
        wait = RETRY[0]
        while not self.over.is_set():
            begun = time.monotonic()
            try:
                with socket.create_connection((self.printer.host, self.port), CONNECT) as raw:
                    with context(self.printer.ca).wrap_socket(
                            raw, server_hostname=self.printer.serial) as sock:
                        check(sock, self.printer.serial)
                        self.talk(sock)
            except (OSError, ValueError, struct.error) as e:
                self.error = e
            self.lost()
            wait = RETRY[0] if time.monotonic() - begun > 60 else min(2 * wait, RETRY[1])
            self.over.wait(wait)

    def talk(self, sock):
        raise NotImplementedError

    def lost(self):
        pass

    def close(self):
        self.over.set()


class Reports(Service):
    """The printer's state, kept up to date over MQTT 3.1.1. One thread owns the
    connection, and sends what other threads put in the outbox."""

    def __init__(self, printer):
        super().__init__(printer, "reports")
        self.state, self.up, self.lock = {}, threading.Event(), threading.Condition()
        self.outbox, self.replies = [], {}  # outbox: (message, set once it is sent)

    def lost(self):
        self.up.clear()
        with self.lock:
            self.state = {}
            self.outbox.clear()

    def talk(self, sock):
        def text(s):
            s = s.encode()
            return struct.pack(">H", len(s)) + s

        def send(kind, body=b""):
            n, size = len(body), b""
            while True:
                n, low = divmod(n, 128)
                size += bytes([low | (128 if n else 0)])
                if not n:
                    break
            sock.sendall(bytes([kind]) + size + body)

        def publish(message):
            send(0x30, text(topic + "request") + json.dumps(message).encode())

        topic = f"device/{self.printer.serial}/"
        send(0x10, text("MQTT") + b"\x04\xc2" + struct.pack(">H", 2 * KEEPALIVE)
             + text(f"monitor-{uuid.uuid4().hex[:12]}") + text(USER) + text(self.printer.code()))
        sock.settimeout(TICK)
        data, heard, asked = b"", time.monotonic(), False
        while not self.over.is_set():
            with self.lock:
                out, self.outbox = self.outbox, []
            for message, gone in out:
                publish(message)
                gone.set()
            try:
                more = sock.recv(65536)
                if not more:
                    raise OSError("the printer closed the connection")
                data, heard, asked = data + more, time.monotonic(), False
            except TimeoutError:
                quiet = time.monotonic() - heard
                if quiet > 2 * KEEPALIVE:
                    raise OSError("the printer stopped answering") from None
                if quiet > KEEPALIVE and not asked:
                    send(0xC0)  # a ping
                    asked = True
            while (packet := self.packet(data)) is not None:
                kind, body, data = packet
                if kind >> 4 == 2:  # the answer to the login
                    if body[1]:
                        raise Refused("the printer turned down the access code")
                    send(0x82, b"\x00\x01" + text(topic + "report") + b"\x00")
                elif kind >> 4 == 9:  # subscribed: ask for everything once
                    publish(dict(pushing=dict(sequence_id="0", command="pushall")))
                elif kind >> 4 == 3:
                    n = 2 + struct.unpack(">H", body[:2])[0] + (2 if kind & 6 else 0)
                    self.take(json.loads(body[n:]))

    @staticmethod
    def packet(data):
        """(kind, body, the rest) of the first packet, or None until it is complete."""
        size = shift = 0
        for i, b in enumerate(data[1:5], 2):
            size |= (b & 127) << shift
            shift += 7
            if b < 128:
                end = i + size
                return (data[0], data[i:end], data[end:]) if len(data) >= end else None
        return None

    def take(self, message):
        p = message.get("print") if isinstance(message, dict) else None
        if not isinstance(p, dict):
            return
        with self.lock:
            if p.get("command") == "push_status":
                if p.get("print_error") and p["print_error"] != self.state.get("print_error"):
                    self.state["error_since"] = time.monotonic()
                for key, value in p.items():
                    self.state[key] = merge_ams(self.state.get(key), value) \
                        if key in ("ams", "vt_tray") else value
                if "gcode_state" in self.state:
                    self.up.set()
            elif "result" in p:
                self.replies[str(p.get("sequence_id"))] = p
            self.lock.notify_all()

    def post(self, message):
        """Send a message. Raises OSError if it doesn't go out."""
        gone = threading.Event()
        with self.lock:
            self.outbox.append((message, gone))
        if not gone.wait(REPLY):
            raise OSError("lost the connection to the printer")

    def ask(self, command):
        """Send a "print" command, and wait for the printer's answer."""
        n = str(time.time_ns() % 10 ** 9)
        self.post(dict(print=dict(command, sequence_id=n)))
        with self.lock:
            self.lock.wait_for(lambda: n in self.replies, REPLY)
            reply = self.replies.pop(n, {})
        if str(reply.get("result", "")).lower() in ("fail", "failed"):
            raise Refused(f"the printer refused: {reply.get('reason') or 'no reason given'}")


class Stills(Service):
    """The latest still of the chamber camera. The connection is opened when a still is
    asked for and closed when none has been for a while."""

    def __init__(self, printer):
        super().__init__(printer, "camera")
        self.jpeg, self.at, self.wanted = None, 0.0, time.monotonic()
        self.new = threading.Condition()

    def talk(self, sock):
        name, code = USER.encode(), self.printer.code().encode()
        sock.sendall(struct.pack("<IIII32s32s", 0x40, 0x3000, 0, 0, name, code))
        sock.settimeout(FRESH)
        stream = sock.makefile("rb")
        while not self.over.is_set():
            head = stream.read(16)
            if len(head) < 16:
                raise Refused("the camera closed the connection: is the access code right?")
            size = struct.unpack("<I", head[:4])[0]
            if size > BIGGEST:
                raise ValueError("no still where one was expected")
            jpeg = stream.read(size)
            if jpeg[:2] != b"\xff\xd8" or jpeg[-2:] != b"\xff\xd9":
                raise ValueError("a broken still")
            with self.new:
                self.jpeg, self.at = jpeg, time.monotonic()
                self.new.notify_all()
            if time.monotonic() - self.wanted > UNUSED:
                self.close()


class Files(ftplib.FTP_TLS):
    """FTP under TLS from the first byte, with the data connections in the same TLS
    session, as the printer requires."""

    def __init__(self, printer):
        super().__init__(context=context(printer.ca), timeout=30)
        self.printer, self._sock = printer, None
        self.connect(printer.host, printer.ports["files"])
        self.login(USER, printer.code())
        self.prot_p()

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.printer.serial)
            check(value, self.printer.serial)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        return self.context.wrap_socket(conn, server_hostname=self.printer.serial,
                                        session=self.sock.session), size

    def fetch(self, command):
        """The answer to a command that sends data, or None if the printer has no such
        file or folder. (ftplib's own methods end with a TLS goodbye, which the printer
        doesn't return.)"""
        self.voidcmd("TYPE I")
        try:
            conn = self.transfercmd(command)
        except ftplib.error_perm:
            return None
        out = io.BytesIO()
        with conn:
            while block := conn.recv(65536):
                out.write(block)
        self.voidresp()
        return out.getvalue()


class Printer:
    """One printer. Connections are opened when they are first needed."""

    def __init__(self, host, serial, code_file, ca=CA, ports=PORTS):
        self.host, self.serial, self.ca, self.ports = host, serial, ca, ports
        self.code_file, self.lock = Path(code_file).expanduser(), threading.Lock()
        self.reports = self.camera = None
        self._job, self.job_lock = (None, None), threading.Lock()

    def code(self):
        return self.code_file.read_text().strip()

    def connected(self):
        """The connection for reports and commands, once it has the printer's state, or
        None."""
        with self.lock:
            if self.reports is None:
                self.reports = Reports(self)
                self.reports.start()
                self.reports.up.wait(FIRST)
        return self.reports if self.reports.up.is_set() else None

    def why(self):
        """Why the printer can't be reached, in words."""
        e = self.reports and self.reports.error
        return str(e) if e else "no answer"

    def link(self):
        """The connection for reports and commands. Raises OSError if there is none."""
        link = self.connected()
        if not link:
            raise OSError(f"can't reach the printer: {self.why()}")
        return link

    def state(self):
        """What the printer says it is doing, with None for what isn't known: status (such
        as "running", "pause", or "finish"), stage ("printing", "idle", or another stage's
        number), layer, layers, task, skipped (the label IDs of the objects being
        skipped), error and health (codes, or ""), signed (whether it refuses our
        commands), and percent and remaining (minutes), the printer's own estimates."""
        link = self.connected()
        s = {}
        if link:
            with link.lock:
                s = copy.deepcopy(link.state)
        status = s.get("gcode_state", "").lower() or None
        stage = s.get("stg_cur")
        if stage in (-1, 255) or status in ("idle", "failed"):
            stage = "idle"  # at rest, the last stage's number can stay behind
        elif stage is not None:
            stage = "printing" if stage == 0 else str(stage)
        lasted = time.monotonic() - s.get("error_since", 0) > LASTS
        code = f"{s.get('print_error') or 0:08X}"
        health = [f"{h['attr']:08X}{h['code']:08X}" for h in s.get("hms") or []
                  if h["code"] >> 16 < INFO]
        fun = s.get("fun")
        ams, filament = ams_details(s)
        return dict(
            status=status, stage=stage, layer=s.get("layer_num"), layers=s.get("total_layer_num"),
            task=s.get("subtask_name") or Path(s.get("gcode_file") or "a print").name,
            skipped=[int(i) for i in s.get("s_obj") or []],
            error=f"{code[:4]}-{code[4:]}" if s.get("print_error") and lasted else "",
            health=", ".join("-".join(re.findall("....", h)) for h in health),
            signed=bool(int(fun, 16) & SIGNED[0] if fun else (s.get("flag3") or 0) & SIGNED[1]),
            percent=s.get("mc_percent"), remaining=s.get("mc_remaining_time"),
            bed=number(s.get("bed_temper"), 0), bed_target=number(s.get("bed_target_temper"), 0),
            nozzle=number(s.get("nozzle_temper"), 0), nozzle_target=number(s.get("nozzle_target_temper"), 0),
            ams=ams, filament=filament,
            fans=dict(part=number(s.get("cooling_fan_speed"), 0, 15),
                      auxiliary=number(s.get("big_fan1_speed"), 0, 15),
                      chamber=number(s.get("big_fan2_speed"), 0, 15)),
            speed=number(s.get("spd_lvl"), 1, 4), wifi=s.get("wifi_signal") or None)

    def still(self):
        """The camera's latest still (a JPEG), or None if there is no fresh one."""
        with self.lock:
            if self.camera is None or self.camera.over.is_set():
                self.camera = Stills(self)
                self.camera.start()
            camera = self.camera
            camera.wanted = time.monotonic()
        fresh = lambda: camera.jpeg and time.monotonic() - camera.at < FRESH
        with camera.new:
            return camera.jpeg if camera.new.wait_for(fresh, FIRST) else None

    def files(self):
        """The contents of the files that may be the current job's, the likeliest
        first."""
        link = self.link()
        with link.lock:
            task, named = (link.state.get(k) or "" for k in ("subtask_name", "gcode_file"))
        names = [named] if named.endswith((".3mf", ".gcode")) else []
        names += [task + end for end in ("", ".gcode.3mf", ".3mf")
                  if task and (task + end).endswith(".3mf")]
        paths = [folder + n.lstrip("/") for n in names for folder in ("/", "/cache/")]
        try:
            with Files(self) as ftp:
                for path in dict.fromkeys(paths):
                    if data := ftp.fetch(f"RETR {path}"):
                        yield data
                # The slicer may have changed the spaces and signs in the name.
                plain = lambda n: re.sub(r"[\W_]+", "", re.sub(r"(\.gcode)?\.3mf$", "", n.lower()))
                for folder in ("/", "/cache/") if task else ():
                    for line in (ftp.fetch(f"NLST {folder}") or b"").decode().splitlines():
                        name = line.rsplit("/", 1)[-1]
                        if (name.endswith(".3mf") and plain(name) == plain(task)
                                and folder + name not in paths):
                            yield ftp.fetch(f"RETR {folder}{name}") or b""
        except ftplib.Error as e:  # such as 425, no connection for the file: try again
            raise OSError(f"the printer's file server said {str(e).strip()}") from e

    def job(self):
        """The current job's file (a .gcode.3mf, or plain G-code). Its number of layers
        has to be the printer's, since an older job's file can have the same name.
        Raises OSError or EOFError if the download fails, ValueError if there is no such
        file. One download at a time: at a print's start the checks and the AI review
        both want the file, and the second then has it from the first."""
        with self.job_lock:
            s = self.state()
            key = s["task"], s["layers"]
            if self._job[0] != key:
                for data in self.files():
                    if layers_in(data) == s["layers"]:
                        self._job = key, data
                        break
                else:
                    raise ValueError(f"the printer has no file for {s['task']} with "
                                     f"{s['layers']} layers")
            return self._job[1]

    def cover(self):
        """The slicer's preview of the plate (a PNG), or None."""
        plate = inside(self.job(), r"Metadata/plate_\d+\.gcode", names=True)
        return plate and inside(self.job(), re.escape(plate[:-len("gcode")]) + "png")

    def names(self):
        """{label ID: name} of the objects on the plate."""
        info = inside(self.job(), r"Metadata/slice_info\.config")
        if not info:
            return {}
        return dict((int(o.get("identify_id")), o.get("name"))
                    for o in ElementTree.fromstring(info).iter("object") if o.get("identify_id"))

    def pause(self):
        """Pause the print. Raises Refused if the printer says no."""
        self.link().ask(dict(command="pause", param=""))

    def send(self, line):
        """Have the printer run a line of G-code."""
        self.link().post(dict(print=dict(sequence_id="0", command="gcode_line",
                                         param=line + "\n")))

    def light(self):
        """Turn the chamber's light on."""
        self.link().post(dict(system=dict(
            sequence_id="0", command="ledctrl", led_node="chamber_light", led_mode="on",
            led_on_time=500, led_off_time=500, loop_times=0, interval_time=0)))

    def close(self):
        for service in (self.reports, self.camera):
            if service:
                service.close()


def inside(data, pattern, names=False):
    """The first file in a 3MF whose name matches a pattern (or that name), or None."""
    if data[:2] != b"PK":
        return None
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        name = next((n for n in z.namelist() if re.fullmatch(pattern, n)), None)
        return name if names or name is None else z.read(name)


def layers_in(data):
    """How many layers a job's file has, or None."""
    text = inside(data, r"Metadata/plate_\d+\.gcode") if data[:2] == b"PK" else data
    found = re.search(rb"; total layer number: (\d+)|total_layer_count: \d+/(\d+)", text or b"")
    return int(found[1] or found[2]) if found else None
