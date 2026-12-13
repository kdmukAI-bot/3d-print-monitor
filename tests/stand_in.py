"""A stand-in for the printer, for tests: MQTT, the camera, and FTP, each under TLS with a
certificate made up for the occasion (with the openssl command)."""
import json
import socket
import ssl
import struct
import subprocess
import threading
import time
from pathlib import Path

SERIAL, CODE = "01P00A000000000", "12345678"


def certificate(folder, serial=SERIAL):
    """(certificate authority, certificate, key) for a printer with a serial number."""
    folder = Path(folder)
    ca, ca_key, crt, key, csr = (folder / n for n in (
        "ca.pem", "ca.key", "printer.pem", "printer.key", "printer.csr"))

    def openssl(*args):
        subprocess.run(["openssl", *map(str, args)], check=True, capture_output=True)

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", 2, "-subj",
            "/CN=Test CA", "-keyout", ca_key, "-out", ca)
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={serial}", "-keyout", key,
            "-out", csr)
    openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-CAcreateserial",
            "-days", 2, "-out", crt)
    return ca, crt, key


class StandIn:
    """state: what it reports; still: a function that gives the latest JPEG; files: {path:
    contents}; heard: the commands it was sent; refuse: whether it turns commands down;
    busy: how many downloads to turn down with 425, as the printer can."""

    def __init__(self, crt, key, state, still=None, files=None):
        self.state, self.still, self.files = dict(state), still, files or {}
        self.heard, self.refuse, self.clients, self.on = [], False, [], True
        self.busy = 0
        self.act = lambda message: None  # called with each command
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(crt, key)
        self.ports = dict((name, self.listen(serve)) for name, serve in (
            ("reports", self.mqtt), ("camera", self.camera), ("files", self.ftp)))

    def listen(self, serve, once=False):
        door = socket.create_server(("127.0.0.1", 0))

        def run():
            while True:
                sock, _ = door.accept()
                if not self.on:
                    sock.close()
                    continue
                threading.Thread(target=self.guard, args=(serve, sock), daemon=True).start()
                if once:
                    return door.close()

        threading.Thread(target=run, daemon=True).start()
        return door.getsockname()[1]

    def guard(self, serve, sock):
        try:
            with self.ctx.wrap_socket(sock, server_side=True) as s:
                self.clients.append(s)
                serve(s)
        except (OSError, struct.error):
            pass  # the client left

    def drop(self):
        """Cut every connection, as when the printer is switched off."""
        for s in self.clients:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.clients.clear()

    # MQTT

    def change(self, **fields):
        """Report a change, and only that."""
        self.state.update(fields)
        self.tell(dict(print=dict(command="push_status", **fields)))

    def tell(self, message):
        topic = f"device/{SERIAL}/report".encode()
        body = struct.pack(">H", len(topic)) + topic + json.dumps(message).encode()
        size, n = b"", len(body)
        while True:
            n, low = divmod(n, 128)
            size += bytes([low | (128 if n else 0)])
            if not n:
                break
        for s in list(self.subscribers):
            try:
                # In two pieces, since a packet can arrive in parts.
                data = b"\x30" + size + body
                s.sendall(data[:40])
                s.sendall(data[40:])
            except OSError:
                self.subscribers.remove(s)

    subscribers = ()

    def mqtt(self, s):
        f = s.makefile("rb")
        while head := f.read(1):
            size = shift = 0
            while True:
                b = f.read(1)[0]
                size |= (b & 127) << shift
                shift += 7
                if b < 128:
                    break
            body, kind = f.read(size), head[0] >> 4
            if kind == 1:
                good = body.endswith(b"bblp" + struct.pack(">H", len(CODE)) + CODE.encode())
                s.sendall(b"\x20\x02\x00" + (b"\x00" if good else b"\x05"))
                if not good:
                    return
            elif kind == 8:
                self.subscribers = [*self.subscribers, s]
                s.sendall(b"\x90\x03" + body[:2] + b"\x00")
            elif kind == 12:
                s.sendall(b"\xd0\x00")
            elif kind == 3:
                n = struct.unpack(">H", body[:2])[0]
                self.command(json.loads(body[2 + n:]))

    def command(self, message):
        if "pushing" in message:
            self.tell(dict(print=dict(command="push_status", **self.state)))
            return
        self.heard.append(message)
        p = message.get("print", {})
        if p.get("command") == "pause":
            answer = dict(result="fail", reason="mqtt message verify failed") if self.refuse \
                else dict(result="success", reason="success")
            self.tell(dict(print=dict(p, **answer)))
        self.act(message)

    # The camera

    def camera(self, s):
        hello = s.recv(80)
        if hello[16:].replace(b"\0", b"") != b"bblp" + CODE.encode():
            return
        last = None
        while True:
            jpeg = self.still()
            if jpeg != last:
                s.sendall(struct.pack("<IIII", len(jpeg), 0, 1, 0))
                s.sendall(jpeg)
                last = jpeg
            time.sleep(0.05)

    # FTP

    def ftp(self, s):
        f, data = s.makefile("rb"), []

        def say(line):
            s.sendall(line.encode() + b"\r\n")

        def give(contents):
            say("150 here it comes")
            while not data:
                time.sleep(0.01)
            data[0].sendall(contents)
            data.pop()  # hold() then closes it, without a TLS goodbye, like the printer
            say("226 done")

        def hold(conn):
            data.append(conn)
            while data:
                time.sleep(0.01)

        say("220 hello")
        while line := f.readline().decode().strip():
            word, _, rest = line.partition(" ")
            if word == "PASS":
                say("230 in" if rest == CODE else "530 wrong")
            elif word == "PASV":
                port = self.listen(hold, once=True)
                say(f"227 here (127,0,0,1,{port // 256},{port % 256})")
            elif word == "RETR":
                if self.busy:
                    self.busy -= 1
                    data.clear()
                    say("425 can't open data connection")
                elif rest in self.files:
                    give(self.files[rest])
                else:
                    data.clear()
                    say("550 no such file")
            elif word == "NLST":
                names = [n.rsplit("/", 1)[1] for n in self.files
                         if n.rsplit("/", 1)[0] + "/" == rest]
                give("".join(n + "\r\n" for n in names).encode())
            else:
                say("331 go on" if word == "USER" else "200 fine")
