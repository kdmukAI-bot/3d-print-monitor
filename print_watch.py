#!/usr/bin/env python3
"""Watch every print on a Bambu Lab P1S through Home Assistant, and send a Telegram
alert with the camera's still when Claude sees a failure in it or the printer reports
one.

Every 30 seconds it reads the printer's state from Home Assistant (the ha-bambulab
integration). While a print runs, every --every seconds it takes a still from the
printer's camera and asks Claude (through the Claude Code CLI, on a Claude plan) whether
the part is still standing and printing cleanly, showing it the slicer's preview of the
plate (Home Assistant's cover image) as what is being printed. It presses the printer's
Pause button once --pause-after checks in a row see a problem. Run as a user service
(print-watch.service), it waits for a print, watches it, and waits for the next. The
finish message's still is taken after the toolhead parks and before the bed drops.

With [checks] on in the settings, it also compares every still with the job's G-code, part
by part and without AI (live_checks.py). What that finds goes to Claude at once, with a
picture of the place before, after, and marked. If Claude agrees, or can't be reached, the
alert goes out. A part that is down then pauses the print at once; anything else counts as
one problem check, with the next one soon after.

    print_watch.py                  # watch prints, forever
    print_watch.py --once           # one check now, no alerts

Settings are read from ~/.config/print-watch/config.toml (see config.example.toml).
Stills and a log go to ~/.cache/print-watch/. Standard library only, except that
cropping the stills (crop_top) and timing the finish message's still need Pillow, and the
checks need what is in requirements.txt.
"""
import argparse
import base64
import datetime
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

CONFIG = Path.home() / ".config" / "print-watch" / "config.toml"
STATE = Path.home() / ".cache" / "print-watch"
POLL = 30  # seconds between reads of the printer's state
EARLY_LAYERS = 25  # unclear stills below this layer don't count toward a notice
BLIND_CHECKS = 2  # checks in a row with no fresh still before a notice
HA_DOWN_POLLS = 10  # polls in a row with no printer state, in a print, before a notice
END_POLL = 3  # seconds between looks for the end of the last layer
PAUSE_TAKES = 120  # seconds for the printer to say that it has paused, before a notice
STEADY = 2.0  # gray levels: if two stills differ less, nothing moved (noise alone: 0.9)
PARKED_BY = 25  # seconds after the last layer; a steady view later may be the lowered bed

# Settings from the config file (load_config fills these in).
HA = ""  # Home Assistant's address
PRINTER = ""  # the printer's entity prefix, e.g. p1s_<serial>
HA_TOKEN = Path()
TELEGRAM_TOKEN = Path()
TELEGRAM_CHAT = Path()
CROP_TOP = 0  # rows cut from the top of each still before Claude sees it
CHECKS = {}  # the [checks] table
OFTEN = 180  # seconds between Claude's checks, at most, while the others aren't working

SYSTEM = """You check stills from the camera inside a Bambu Lab P1S 3D printer, looking
for a failed print. Reply with one JSON object and nothing else:
{"status": "ok" | "problem" | "unclear", "reason": "<one short sentence>"}

The camera is fixed in the chamber's left wall near the front, a little above the
nozzle's height, looking right and slightly back across the plate; the top of the frame
may be cropped off. You may
also get the slicer's preview of the plate: what is being printed, as it will look when
finished, drawn from a different angle than the camera's. Compare the part's shape so
far with the lower part of that preview, up to the share of its height already printed.
The print bed moves down as the print grows, so the part sinks in the frame over time
while the toolhead stays near the top. A white box standing at the back of the chamber
may be an air filter, not a print. Glue on the plate can leave white haze and marks
there.

"problem" means a failure you can see: the part knocked over, broken off, or shifted
on the plate; loose strands or a tangle of plastic ("spaghetti") on or around the part
or the nozzle; a blob of plastic stuck round the nozzle; or plastic coming out with no
part under it. "unclear" means you can't judge: the part is hidden (for example behind
the toolhead), the image is dark or blurred, or no part is in view. Otherwise "ok".
Don't call a small cosmetic flaw a problem. When an earlier still that was judged ok
is given too, use it to see what changed."""

TOOLHEAD_HIDES = "The toolhead may hide part of it in some stills."
FOUND = """A program compares every still with the print's G-code. It just reported:
{what}. This picture shows the place: from top to bottom, before it happened (this panel
may be missing), after, and the same view marked. The first two are as the camera saw
them. In the marked one, green outlines are where parts should be, a red ghost is a part
that should be there and isn't, and what the program takes for misplaced filament has a
red rim. The program can be fooled by light, reflections, or a hand in the chamber. Judge
from the unmarked panels whether it is right."""
RESUMED = """A person has looked at the print since it was paused, and resumed it. What
the earlier still shows is fine to go on with, so only something new is a problem."""


def log(msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "watch.log", "a") as f:
        f.write(line + "\n")


def ha(path, data=None, raw=False):
    """GET (or POST data to) Home Assistant's REST API."""
    req = urllib.request.Request(HA + path, method="POST" if data is not None else "GET")
    req.add_header("Authorization", "Bearer " + HA_TOKEN.read_text().strip())
    body = None
    if data is not None:
        req.add_header("Content-Type", "application/json")
        body = json.dumps(data).encode()
    with urllib.request.urlopen(req, body, timeout=20) as r:
        out = r.read()
    return out if raw else json.loads(out)


def state(kind, name):
    try:
        return ha(f"/api/states/{kind}.{PRINTER}_{name}")["state"]
    except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
        log(f"can't read {kind}.{name}: {e}")
        return None


def printer():
    """The printer's state, as a dict of the few entities the watcher uses."""
    return dict(status=state("sensor", "print_status"),
                stage=state("sensor", "current_stage"),
                layer=state("sensor", "current_layer"),
                layers=state("sensor", "total_layer_count"),
                task=state("sensor", "task_name"),
                remaining=state("sensor", "remaining_time"),
                error=state("binary_sensor", "print_error"),
                hms=state("binary_sensor", "hms_errors"))


def snapshot():
    """A JPEG still from the printer's camera, or None if it can't be had."""
    try:
        return ha(f"/api/camera_proxy/camera.{PRINTER}_camera", raw=True)
    except (urllib.error.URLError, OSError) as e:
        log(f"no still from the camera: {e}")
        return None


def save(jpeg, tag):
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / f"{datetime.datetime.now():%Y%m%d-%H%M%S}-{tag}.jpg"
    path.write_bytes(jpeg)
    stills = sorted(STATE.glob("*-ok.jpg"))
    for old in stills[:-40]:  # keep the last 40 good stills; keep every problem still
        old.unlink()
    return path


def fetch_gcode():
    """The current job's file, as ha-bambulab 2.4 keeps it: under
    /local/media/ha-bambulab/<serial>/prints/, and named in the gcode_file_downloaded
    sensor. (Its 3.0 release moves that cache.)"""
    name, serial = state("sensor", "gcode_file_downloaded"), state("sensor", "serial_number")
    if not name or not serial or name in ("unknown", "unavailable"):
        raise ValueError("Home Assistant names no downloaded G-code for this print")
    return ha(f"/local/media/ha-bambulab/{urllib.parse.quote(serial)}/prints/"
              f"{urllib.parse.quote(Path(name).name)}", raw=True)


def skipped_objects(otherwise):
    """The label IDs of the objects that the printer is skipping."""
    try:
        a = ha(f"/api/states/sensor.{PRINTER}_skipped_objects")["attributes"]
        return [int(i) for i in a["objects"]]
    except (OSError, KeyError, TypeError, ValueError):
        return otherwise


def skipped_note():
    """For Claude: the names of the objects that the printer is skipping, or nothing."""
    try:
        names = ha(f"/api/states/sensor.{PRINTER}_printable_objects")["attributes"]["objects"]
        names = [names[str(i)] for i in skipped_objects([]) if str(i) in names]
    except (OSError, KeyError, TypeError, ValueError):
        return ""
    return (f" Skipped on purpose, so missing or unfinished: {', '.join(names)}."
            if names else "")


def cover():
    """The slicer's preview of the plate being printed (a PNG), or None."""
    try:
        return ha(f"/api/image_proxy/image.{PRINTER}_cover_image", raw=True)
    except (urllib.error.URLError, OSError) as e:
        log(f"no preview of the plate: {e}")
        return None


def crop(jpeg):
    """The still without its top CROP_TOP rows (the gantry and the toolhead's upper
    body), so Claude looks at the plate and the nozzle's plane."""
    if not CROP_TOP:
        return jpeg
    from PIL import Image  # only needed for cropping
    im = Image.open(io.BytesIO(jpeg))
    out = io.BytesIO()
    im.crop((0, min(CROP_TOP, im.height - 1), im.width, im.height)).save(
        out, "JPEG", quality=90)
    return out.getvalue()


def differ(a, b):
    """The mean difference between two stills, in gray levels."""
    from PIL import Image, ImageChops, ImageStat  # only needed here and for cropping
    a, b = (Image.open(io.BytesIO(j)).convert("L").resize((320, 180)) for j in (a, b))
    return ImageStat.Stat(ImageChops.difference(a, b)).mean[0]


class FinishStill(threading.Thread):
    """Catches the still for the finish message. After the last layer the toolhead parks
    at the back and stands still while the AMS pulls the filament back (about 15 s). Then
    the bed drops 100 mm, which takes most of the print out of view, and only then does
    the status turn to "finish". So this takes stills from the end of the last layer and
    keeps the first one in which nothing has moved since the two before it, or the first
    of all if that never comes. It has its own thread because a check by Claude can take
    longer than the toolhead stays parked."""

    def __init__(self):
        super().__init__(daemon=True)
        self.jpeg, self.over = None, threading.Event()

    def run(self):
        try:
            self.wait_for_end()
            self.take()
        except Exception as e:  # the finish message then falls back to a still of its own
            log(f"no still from before the bed dropped: {e!r}")

    def wait_for_end(self):
        begun = False  # at first, the layers may still be the last print's
        while not self.over.is_set():
            try:
                layer = int(float(state("sensor", "current_layer")))
                layers = int(float(state("sensor", "total_layer_count")))
            except (TypeError, ValueError):
                self.over.wait(POLL)
                continue
            begun = begun or layer < layers
            if begun and layer >= layers and state("sensor", "current_stage") == "idle":
                return
            self.over.wait(END_POLL)

    def take(self):
        start, last, steady = time.monotonic(), None, 0
        while not self.over.is_set() and time.monotonic() - start < PARKED_BY:
            jpeg = snapshot()
            if jpeg is not None and jpeg != last:
                self.jpeg = self.jpeg or jpeg
                steady = steady + 1 if last and differ(jpeg, last) < STEADY else 0
                last = jpeg
                if steady == 2:
                    self.jpeg = jpeg
                    return
            self.over.wait(1)


def load_config(path):
    """Read the settings file into the module's settings."""
    global HA, PRINTER, HA_TOKEN, TELEGRAM_TOKEN, TELEGRAM_CHAT, CROP_TOP, CHECKS
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    ha_cfg, tg = cfg["home_assistant"], cfg["telegram"]
    HA = ha_cfg["url"].rstrip("/")
    PRINTER = ha_cfg["printer"]
    HA_TOKEN = Path(ha_cfg["token_file"]).expanduser()
    TELEGRAM_TOKEN = Path(tg["token_file"]).expanduser()
    TELEGRAM_CHAT = Path(tg["chat_id_file"]).expanduser()
    CROP_TOP = int(cfg.get("camera", {}).get("crop_top", 0))
    CHECKS = cfg.get("checks", {})


def image_block(data, media_type="image/jpeg"):
    return dict(type="image", source=dict(type="base64", media_type=media_type,
                                          data=base64.b64encode(data).decode()))


def judge(jpeg, earlier, preview, part, where, model, claude, found=None):
    """Ask Claude about a still: (status, reason). earlier is the last still judged ok,
    preview the slicer's preview of the plate, and part a description; any may be None.
    found: a live_checks.Problem, to judge its picture in place of the still."""
    content = []
    if preview is not None:
        content += [dict(type="text", text="The slicer's preview of the plate, finished:"),
                    image_block(preview, "image/png")]
    if earlier is not None:
        content += [dict(type="text", text="An earlier still, judged ok:"),
                    image_block(crop(earlier))]
    content += [dict(type="text", text=FOUND.format(what=found.what) if found else
                     "The still to judge, taken just now:"),
                image_block(found.jpeg if found else crop(jpeg)),
                dict(type="text", text=(f"What is printing: {part} " if part else "")
                     + f"{where} {TOOLHEAD_HIDES} Reply with the JSON object only.")]
    msg = dict(type="user", message=dict(role="user", content=content))
    cmd = [claude, "-p", "--model", model, "--input-format", "stream-json",
           "--output-format", "stream-json", "--verbose", "--tools", "",
           "--strict-mcp-config", "--no-session-persistence", "--system-prompt", SYSTEM]
    try:
        run = subprocess.run(cmd, input=json.dumps(msg) + "\n", capture_output=True,
                             text=True, timeout=180, cwd=STATE)
    except subprocess.TimeoutExpired:
        return "error", "Claude took over 3 minutes to answer"
    result = None
    for line in run.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "result":
            result = ev
    if result is None or result.get("is_error"):
        tail = (run.stderr or run.stdout)[-300:].strip()
        return "error", f"Claude gave no answer (exit {run.returncode}): {tail}"
    text = result.get("result", "").strip()
    start, end = text.find("{"), text.rfind("}")
    try:
        verdict = json.loads(text[start:end + 1])
        status = verdict["status"]
        if status not in ("ok", "problem", "unclear"):
            raise ValueError(status)
        return status, verdict.get("reason", "")
    except (ValueError, KeyError):
        return "error", f"Claude's answer wasn't the expected JSON: {text[:200]}"


def telegram(text, jpeg=None):
    """Send a message, with the still as a photo if one is given, to the Telegram chat
    in the settings. Failures are logged, never raised."""
    token = TELEGRAM_TOKEN.read_text().strip()
    chat = TELEGRAM_CHAT.read_text().strip()
    url = f"https://api.telegram.org/bot{token}/"
    try:
        if jpeg is None:
            body = json.dumps(dict(chat_id=chat, text=text)).encode()
            req = urllib.request.Request(url + "sendMessage", body,
                                         {"Content-Type": "application/json"})
        else:
            b = uuid.uuid4().hex
            parts = []
            for k, v in (("chat_id", chat), ("caption", text[:1024])):
                parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"'
                             f"\r\n\r\n{v}\r\n".encode())
            parts.append(f'--{b}\r\nContent-Disposition: form-data; name="photo"; '
                         f'filename="still.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'.encode()
                         + jpeg + b"\r\n")
            parts.append(f"--{b}--\r\n".encode())
            req = urllib.request.Request(url + "sendPhoto", b"".join(parts),
                                         {"Content-Type": f"multipart/form-data; boundary={b}"})
        urllib.request.urlopen(req, timeout=30).read()
    except (urllib.error.URLError, OSError) as e:
        # The URL holds the bot's token, so log only the error's kind.
        log(f"Telegram send failed: {type(e).__name__}")


def pause():
    try:
        ha("/api/services/button/press", dict(entity_id=f"button.{PRINTER}_pause_printing"))
        return True
    except (urllib.error.URLError, OSError) as e:
        log(f"pause failed: {e}")
        return False


def pause_and_tell():
    """Press Pause and send a message: the time of the press, or None if it failed."""
    done = pause()
    telegram("Pressed Pause on the P1S." if done else
             "Tried to pause the P1S, but it failed.")
    return time.time() if done else None


def where(p):
    try:
        layer, layers = int(float(p["layer"])), int(float(p["layers"]))
    except (TypeError, ValueError):
        return ""
    if layers <= 0:
        return ""
    return (f"It is on layer {layer} of {layers}, about {100 * layer // layers}% of the "
            f"way up.")


def once(args, claude):
    p = printer()
    log(f"printer: {p}")
    jpeg = snapshot()
    if jpeg is None:
        sys.exit(1)
    path = save(jpeg, "once")
    t = time.time()
    status, reason = judge(jpeg, None, cover(), args.part, where(p) + skipped_note(),
                           args.model, claude)
    log(f"{status}: {reason} ({time.time() - t:.0f} s, {path})")


def serve(args, claude):
    """Watch every print: wait for one to start, watch it, and wait again."""
    log(f"watching for prints; checks every {args.every} s with {args.model}, "
        f"pause after {args.pause_after or 'never'}")
    while True:
        while printer()["status"] not in ("running", "pause"):
            time.sleep(POLL)
        watch(args, claude)


def start_checks(found, record):
    """The checks on every still, started, or None if they are off or can't run."""
    if not CHECKS.get("enabled"):
        return None
    # Run as a script, this module is __main__; without this, live_checks would import a
    # second copy of it, with none of the settings.
    sys.modules.setdefault("print_watch", sys.modules[__name__])
    try:
        from live_checks import LiveChecks
    except ImportError as e:
        log(f"the checks on every still need requirements.txt: {e}")
        return None
    files = (Path(CHECKS.get(k, d)).expanduser() for k, d in (
        ("camera", CONFIG.parent / "camera.json"),
        ("toolhead", "~/.local/share/print-watch/toolhead-library.npz")))
    checks = LiveChecks(*files, found, record)
    checks.start()
    return checks


def watch(args, claude):
    """Watch the print that is running, until it ends."""
    p = printer()
    task = p["task"]
    jpeg = snapshot()
    pausing = (f"pauses the print after {args.pause_after} failed checks in a row"
               if args.pause_after else "never pauses the print")
    telegram(f"Watching {task} on the P1S: a still every {args.every // 60} min, "
             f"judged by Claude {args.model}; {pausing}. {where(p)}", jpeg)
    log(f"print started: {task}")
    final = FinishStill()
    final.start()
    problems = queue.Queue()
    checks = start_checks(problems, args.record and Path(args.record).expanduser()
                          / f"{datetime.datetime.now():%Y%m%d-%H%M%S}")
    note = ""  # what Claude should know besides the layer
    halted, pressed = False, None  # the printer is paused; when this pressed Pause
    earlier, strikes, unclear, errors, flagged = None, 0, 0, 0, False
    last_check, last_jpeg, blind, no_state = 0.0, None, 0, 0
    while True:
        p = printer()
        no_state = no_state + 1 if p["status"] is None else 0
        if no_state == HA_DOWN_POLLS:
            telegram(f"The print watcher can't read the P1S's state from Home Assistant, "
                     f"so it isn't watching {task}.")
        if p["status"] in ("finish", "failed", "idle"):
            final.over.set()
            if checks:
                checks.over.set()
            final.join(30)
            if p["status"] == "finish":
                jpeg = final.jpeg or snapshot()
                if jpeg:
                    save(jpeg, "finish")
                telegram(f"{task} finished on the P1S.", jpeg)
            else:
                telegram(f"{task} on the P1S ended: {p['status']}.", snapshot())
            log(f"print ended: {p['status']}")
            return
        if p["status"] == "pause":
            halted = True
        elif p["status"] == "running" and halted:
            # Whoever paused it: start counting again, and pause again if needed.
            log("resumed after a pause")
            halted, pressed, strikes = False, None, 0
            earlier, note = snapshot(), f" {RESUMED}"
            last_check = time.time()
        elif p["status"] == "running" and pressed and time.time() - pressed > PAUSE_TAKES:
            telegram(f"Pressed Pause, but the P1S still says that it is printing {task}.")
            log("the pause didn't take")
            pressed = None
        if (p["error"] == "on" or p["hms"] == "on") and not flagged:
            telegram(f"The P1S reports an error on {task} (print error {p['error']}, "
                     f"HMS {p['hms']}). {where(p)}", snapshot())
            log(f"printer error: {p}")
        flagged = p["error"] == "on" or p["hms"] == "on"
        rare = checks and checks.working() and not strikes
        every = args.every if rare else min(args.every, OFTEN)
        if p["status"] == "running" and time.time() - last_check >= every:
            last_check = time.time()
            jpeg = snapshot()
            # A live camera never gives the same JPEG twice, so an identical one means
            # Home Assistant is serving a frozen frame (it lost the printer's camera).
            if jpeg is None or jpeg == last_jpeg:
                blind += 1
                log(f"layer {p['layer']}/{p['layers']}: no fresh still "
                    f"({'none' if jpeg is None else 'same as the last'})")
                if blind == BLIND_CHECKS:
                    telegram(f"The print watcher has had no fresh camera still for "
                             f"{blind} checks, so it can't see {task}. {where(p)}")
            else:
                blind, last_jpeg = 0, jpeg
                status, reason = judge(jpeg, earlier, cover(), args.part,
                                       where(p) + skipped_note() + note, args.model, claude)
                save(jpeg, status)
                log(f"layer {p['layer']}/{p['layers']}: {status}: {reason}")
                if status == "ok":
                    earlier, strikes, unclear, errors = jpeg, 0, 0, 0
                elif status == "problem":
                    strikes += 1
                    if strikes in (1, 2) or strikes % 5 == 0:
                        telegram(f"Possible failure on {task} ({strikes} check"
                                 f"{'s' if strikes > 1 else ''} in a row): {reason} "
                                 f"{where(p)}", jpeg)
                    if args.pause_after and strikes >= args.pause_after and not pressed:
                        pressed = pause_and_tell()
                elif status == "unclear":
                    # The first few millimeters are too thin to see from the camera.
                    if int(float(p["layer"] or 0)) >= EARLY_LAYERS:
                        unclear += 1
                    if unclear == 3:
                        telegram(f"Three stills in a row of {task} were unclear: "
                                 f"{reason}", jpeg)
                else:
                    errors += 1
                    if errors == 3:
                        telegram(f"The print watcher can't get a judgment: {reason}")
        try:
            found = problems.get(timeout=POLL)
        except queue.Empty:
            continue
        p = printer()
        if p["status"] != "running":
            continue
        status, reason = judge(None, None, cover(), args.part,
                               where(p) + skipped_note() + note, args.model, claude, found)
        save(found.jpeg, f"found-{status}")
        log(f"layer {p['layer']}/{p['layers']}: {found.what}. Claude: {status}: {reason}")
        if status == "ok":
            continue
        says = dict(problem=f"Claude agrees: {reason}", unclear=f"Claude can't tell: {reason}",
                    error="Claude couldn't be asked.")[status]
        telegram(f"Possible failure on {task}: {found.what}. {says} {where(p)}", found.jpeg)
        if status == "unclear":
            continue
        strikes, last_check = strikes + 1, time.time()
        if args.pause_after and not pressed and (found.failed or strikes >= args.pause_after):
            pressed = pause_and_tell()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--part", default=None,
                    help="what is printing, as Claude should picture it (optional: Claude "
                         "also gets the slicer's preview of the plate)")
    ap.add_argument("--every", type=int, default=180, help="seconds between checks")
    ap.add_argument("--model", default="sonnet", help="Claude model for the checks")
    ap.add_argument("--pause-after", type=int, default=2,
                    help="press Pause after this many problem checks in a row (0: never)")
    ap.add_argument("--record", metavar="FOLDER",
                    help="with the checks on every still: keep the stills of each print in "
                         "a folder of its own in here, for replay.py and overlay.py")
    ap.add_argument("--once", action="store_true", help="one check now, no alerts")
    ap.add_argument("--config", default=str(CONFIG), help="the settings file")
    args = ap.parse_args()
    load_config(args.config)
    claude = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
    if not os.access(claude, os.X_OK):
        sys.exit("can't find the claude CLI")
    STATE.mkdir(parents=True, exist_ok=True)
    (once if args.once else serve)(args, claude)


if __name__ == "__main__":
    main()
