#!/usr/bin/env python3
"""Watch every print on a Bambu Lab P1S or A1, and send a Telegram alert with the camera's still
when the AI review sees a failure in it or the printer reports one.

It stays connected to the printer over the local network (printer.py), which reports every
change of its state. While a print runs, every --every seconds it takes a still from the
printer's camera and asks an AI agent (the AI review; see ask_claude) whether the part is
still standing and printing cleanly, showing it the slicer's preview of the plate as what
is being printed. It pauses the print once --pause-after checks see a problem
without a good verdict between them. As a user service (3d-print-monitor.service),
it watches each print and waits for the next, even if the printer goes off. The finish
message's still is taken after the toolhead parks and before the bed drops.

With [page] on, it serves a web page that shows the print as it happens (live_page.py).

With [checks] on in the settings, it also compares every still with the job's G-code, part
by part and without AI (live_checks.py). What that finds goes to the AI review at once,
with a picture of the place before, after, and marked. If the AI review agrees, or can't
be run, the alert goes out. A part that is down then pauses the print at once; anything else counts as
one problem check, with the next one soon after.

With --no-ai there is no AI review, and no AI agent is needed: what the checks without AI
find goes out as they found it, the page works as before, and there are no looks every
--every seconds.

    monitor.py                  # watch prints, forever
    monitor.py --once           # one check now, no alerts

Settings are read from ~/.config/3d-print-monitor/config.toml (see config.example.toml).
Stills and a log go to ~/.cache/3d-print-monitor/. Standard library only, except that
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
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from printer import Printer

CONFIG = Path.home() / ".config" / "3d-print-monitor" / "config.toml"
STATE = Path.home() / ".cache" / "3d-print-monitor"
POLL = 5  # seconds between looks at the printer's state
EARLY_LAYERS = 25  # unclear stills below this layer don't count toward a notice
BLIND_CHECKS = 2  # checks in a row with no fresh still before a notice
GONE = 300  # seconds without the printer, in a print, before a notice
END_POLL = 3  # seconds between looks for the end of the last layer
PAUSE_TAKES = 120  # seconds for the printer to say that it has paused, before a notice
STEADY = 2.0  # gray levels: if two stills differ less, nothing moved (noise alone: 0.9)
PARKED_BY = 25  # seconds after the last layer; a steady view later may be the lowered bed

# Settings from the config file (load_config fills these in).
PRINTER = None  # a printer.Printer
MODEL = "P1S"  # the printer's model: a key of SCENES
TELEGRAM_TOKEN = Path()
TELEGRAM_CHAT = Path()
CROP_TOP = 0  # rows cut from the top of each still before the AI review sees it
CHECKS = {}  # the [checks] table
PAGE_SETTINGS = {}  # the [page] table
PAGE = None  # the live_page.Page, if it runs
OFTEN = 180  # the most seconds between the AI review's looks while the checks don't work
reached = None  # whether the printer could be reached at the last look

SYSTEM = """You check stills from the camera {inside} a Bambu Lab {model} 3D printer, looking
for a failed print. Reply with one JSON object and nothing else:
{{"status": "ok" | "problem" | "unclear", "reason": "<one short sentence>"}}

{camera} You may
also get the slicer's preview of the plate: what is being printed, as it will look when
finished, drawn from a different angle than the camera's. Compare the part's shape so
far with the lower part of that preview, up to the share of its height already printed.
{scene} Glue on the plate can leave white haze and marks
there.

"problem" means a failure you can see: the part knocked over, broken off, or shifted
on the plate; loose strands or a tangle of plastic ("spaghetti") on or around the part
or the nozzle; a blob of plastic stuck round the nozzle; or plastic coming out with no
part under it. "unclear" means you can't judge: the part is hidden (for example behind
the toolhead), the image is dark or blurred, or no part is in view. Otherwise "ok".
Don't call a small cosmetic flaw a problem. When an earlier still that was judged ok
is given too, use it to see what changed."""

# What the AI review is told about each model: its camera, and what to expect in view.
SCENES = {
    "P1S": dict(
        inside="inside",
        camera="""The camera is fixed in the chamber's left wall near the front, a little above the
nozzle's height, looking right and slightly back across the plate; the top of the frame
may be cropped off.""",
        scene="""The print bed moves down as the print grows, so the part sinks in the frame over time
while the toolhead stays near the top. A white box standing at the back of the chamber
may be an air filter, not a print."""),
    "A1": dict(
        inside="of",
        camera="""The printer is open, with no chamber, so the room and people may be in view behind it;
the top of the frame may be cropped off.""",
        scene="""The print bed slides back and forth all the time, carrying the part with it, and the
toolhead rises as the print grows. So the part's place in the frame and its distance
differ from one still to the next, and it may be blurred: neither means that it came
loose. Judge whether it still stands on the plate the way it was printed. The printer
purges and wipes its nozzle beside the plate, so small curls of plastic there are
normal."""),
}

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
    with open(STATE / "monitor.log", "a") as f:
        f.write(line + "\n")


def on_page(text):
    """Put something on the live page's list, if it runs."""
    if PAGE:
        PAGE.event(text)


def printer():
    """The printer's state (see Printer.state). Logs when it comes and goes."""
    global reached
    s = PRINTER.state()
    if reached != (s["status"] is not None):
        reached = s["status"] is not None
        log("connected to the printer" if reached else f"no printer: {PRINTER.why()}")
    return s


def snapshot():
    """A JPEG still from the printer's camera, or None if it can't be had."""
    jpeg = PRINTER.still()
    if jpeg is None:
        log(f"no still from the camera: {PRINTER.camera.error or 'no answer'}")
    return jpeg


def save(jpeg, tag):
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / f"{datetime.datetime.now():%Y%m%d-%H%M%S}-{tag}.jpg"
    path.write_bytes(jpeg)
    stills = sorted(STATE.glob("*-ok.jpg"))
    for old in stills[:-40]:  # keep the last 40 good stills; keep every problem still
        old.unlink()
    return path


def skipped_note():
    """For the AI review: the names of the objects that the printer is skipping, or
    nothing."""
    try:
        names = PRINTER.names()
        names = [names[i] for i in PRINTER.state()["skipped"] if i in names]
    except (OSError, EOFError, ValueError):
        return ""
    return (f" Skipped on purpose, so missing or unfinished: {', '.join(names)}."
            if names else "")


def cover():
    """The slicer's preview of the plate being printed (a PNG), or None."""
    try:
        return PRINTER.cover()
    except (OSError, EOFError, ValueError) as e:
        log(f"no preview of the plate: {e}")
        return None


def crop(jpeg):
    """The still without its top CROP_TOP rows (the gantry and the toolhead's upper
    body), so the AI review looks at the plate and the nozzle's plane."""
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
    of all if that never comes. It has its own thread because a look by the AI review can
    take longer than the toolhead stays parked."""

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
            p = PRINTER.state()
            if p["layer"] is not None and p["layers"]:
                begun = begun or p["layer"] < p["layers"]
                if begun and p["layer"] >= p["layers"] and p["stage"] == "idle":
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
    global PRINTER, MODEL, TELEGRAM_TOKEN, TELEGRAM_CHAT, CROP_TOP, CHECKS, PAGE_SETTINGS
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    p, tg = cfg["printer"], cfg["telegram"]
    PRINTER = Printer(p["host"], p["serial"], p["access_code_file"])
    TELEGRAM_TOKEN = Path(tg["token_file"]).expanduser()
    TELEGRAM_CHAT = Path(tg["chat_id_file"]).expanduser()
    CROP_TOP = int(cfg.get("camera", {}).get("crop_top", 0))
    CHECKS = cfg.get("checks", {})
    PAGE_SETTINGS = cfg.get("page", {})
    MODEL = p.get("model", "P1S")
    if MODEL not in SCENES:
        sys.exit(f"[printer] model is {MODEL!r}, but has to be one of: {', '.join(SCENES)}")
    if MODEL == "A1" and CHECKS.get("enabled"):
        sys.exit("[checks] can't be on with an A1 yet: its bed slides (docs/a1.md)")


def image_block(data, media_type="image/jpeg"):
    return dict(type="image", source=dict(type="base64", media_type=media_type,
                                          data=base64.b64encode(data).decode()))


def judge(jpeg, earlier, preview, part, where, model, agent, found=None):
    """Ask the AI review about a still: (status, reason). earlier is the last still judged
    ok, preview the slicer's preview of the plate, and part a description; any may be
    None. found: a live_checks.Problem, to judge its picture in place of the still. agent
    and model: the AI agent to ask, and its model."""
    content = []  # text, and images as (bytes, media type)
    if preview is not None:
        content += ["The slicer's preview of the plate, finished:", (preview, "image/png")]
    if earlier is not None:
        content += ["An earlier still, judged ok:", (crop(earlier), "image/jpeg")]
    content += [FOUND.format(what=found.what) if found else "The still to judge, taken just now:",
                (found.jpeg if found else crop(jpeg), "image/jpeg"),
                (f"What is printing: {part} " if part else "")
                + f"{where} {TOOLHEAD_HIDES} Reply with the JSON object only."]
    try:
        text = ask_claude(agent, model, SYSTEM.format(model=MODEL, **SCENES[MODEL]), content)
    except AgentError as e:
        return "error", str(e)
    start, end = text.find("{"), text.rfind("}")
    try:
        verdict = json.loads(text[start:end + 1])
        status = verdict["status"]
        if status not in ("ok", "problem", "unclear"):
            raise ValueError(status)
        return status, verdict.get("reason", "")
    except (ValueError, KeyError):
        return "error", f"The AI agent's answer wasn't the expected JSON: {text[:200]}"


class AgentError(Exception):
    """The AI agent gave no answer: why, in words."""


# The AI agent. The AI review was built and tested only with Claude, through the Claude
# Code CLI on a Claude plan: these two functions are all that is particular to it, and
# another agent would need its own pair.

def find_claude():
    """The Claude Code CLI's path, or None if it isn't installed."""
    cli = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
    return cli if os.access(cli, os.X_OK) else None


def ask_claude(cli, model, system, content):
    """Claude's answer, in text, to the system prompt and the content (text, and images as
    (bytes, media type)), through the Claude Code CLI at cli. The images go in as base64
    blocks in one stream-json message, so Claude needs no tools, and --system-prompt
    replaces Claude Code's own prompt. Raises AgentError if no answer comes."""
    blocks = [dict(type="text", text=x) if isinstance(x, str) else image_block(*x)
              for x in content]
    msg = dict(type="user", message=dict(role="user", content=blocks))
    cmd = [cli, "-p", "--model", model, "--input-format", "stream-json",
           "--output-format", "stream-json", "--verbose", "--tools", "",
           "--strict-mcp-config", "--no-session-persistence", "--system-prompt", system]
    try:
        run = subprocess.run(cmd, input=json.dumps(msg) + "\n", capture_output=True,
                             text=True, timeout=180, cwd=STATE)
    except subprocess.TimeoutExpired:
        raise AgentError("The AI agent took over 3 minutes to answer")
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
        raise AgentError(f"The AI agent gave no answer (exit {run.returncode}): {tail}")
    return result.get("result", "").strip()


def telegram(text, jpeg=None, link=None):
    """Send a message, with the still as a photo if one is given, to the Telegram chat
    in the settings, and to the live page's list. link: the live page's address, for
    Telegram only. Failures are logged, never raised."""
    on_page(text)
    if link:
        text = f"{text} Live view: {link}"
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


def pause(task, seen):
    """Pause the print and send a message: the time of the command, or None if it
    failed."""
    # Getting a judgment and sending the alert can take minutes. Don't act
    # on an old still if the printer stopped, switched jobs or started over.
    now = PRINTER.state()
    if (now["status"] != "running" or now["signed"] or seen["signed"]
            or task != seen["task"] or task != now["task"]
            or now["layers"] != seen["layers"] or (now["layer"] or 0) < (seen["layer"] or 0)):
        log("skipping pause: cannot confirm the same running print with pause available")
        return None
    try:
        PRINTER.pause()
    except OSError as e:
        log(f"pause failed: {e}")
        telegram(f"Tried to pause the {MODEL}, but it failed: {e}")
        return None
    telegram(f"Sent a pause request to the {MODEL}.")
    return time.time()


def where(p):
    if p["layer"] is None or not p["layers"]:
        return ""
    return (f"It is on layer {p['layer']} of {p['layers']}, about "
            f"{100 * p['layer'] // p['layers']}% of the way up.")


def once(args, agent):
    p = printer()
    log(f"printer: {p}")
    jpeg = snapshot()
    if jpeg is None:
        sys.exit(1)
    path = save(jpeg, "once")
    t = time.time()
    status, reason = judge(jpeg, None, cover(), args.part, where(p) + skipped_note(),
                           args.model, agent)
    log(f"{status}: {reason} ({time.time() - t:.0f} s, {path})")


def serve(args, agent):
    """Watch every print: wait for one to start, watch it, and wait again."""
    asking = (f"the AI review every {args.every} s with {args.model}" if agent
              else "without the AI review")
    log(f"watching for prints; {asking}, pause after {args.pause_after or 'never'}")
    while True:
        while printer()["status"] not in ("running", "pause"):
            time.sleep(POLL)
        watch(args, agent)


def start_page():
    """Serve the live page, if it is on."""
    global PAGE
    if not PAGE_SETTINGS.get("enabled"):
        return
    from live_page import Page
    host, port = PAGE_SETTINGS.get("host", "127.0.0.1"), int(PAGE_SETTINGS.get("port", 8765))
    try:
        page = Page(host, port, PRINTER, log, STATE, bool(CHECKS.get("enabled")))
        if MODEL == "A1":
            page.why = "The A1's bed slides. Only the camera view is available."
        PAGE = page.start()
    except OSError as e:
        log(f"no live page: can't serve it on {host}:{port}: {e}")
        return
    log(f"the live page is at {page_link()}")


def page_link():
    """The live page's address for messages: [page] link, or else one made from host
    and port, with this computer's name when host is all of its addresses."""
    if PAGE_SETTINGS.get("link"):
        return PAGE_SETTINGS["link"]
    host, port = PAGE_SETTINGS.get("host", "127.0.0.1"), int(PAGE_SETTINGS.get("port", 8765))
    if host in ("0.0.0.0", "::", ""):
        host = socket.gethostname()
    return f"http://{host}:{port}/"


def start_checks(found, record):
    """The checks on every still, started, or None if they are off or can't run."""
    if not CHECKS.get("enabled"):
        return None
    # Run as a script, this module is __main__; without this, live_checks would import a
    # second copy of it, with none of the settings.
    sys.modules.setdefault("monitor", sys.modules[__name__])
    # More threads make numpy's work here no faster, and keep several cores busy. It reads
    # this when it is first imported, which is below.
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    try:
        from live_checks import LiveChecks
    except ImportError as e:
        log(f"the checks on every still need requirements.txt: {e}")
        return None
    files = (Path(CHECKS.get(k, d)).expanduser() for k, d in (
        ("camera", CONFIG.parent / "camera.json"),
        ("toolhead", "~/.local/share/3d-print-monitor/toolhead-library.npz"),
        ("plates", "~/.local/share/3d-print-monitor/plates")))
    checks = LiveChecks(*files, found, record)
    checks.start()
    return checks


def watch(args, agent):
    """Watch the print that is running, until it ends."""
    p = printer()
    task = p["task"]
    jpeg = snapshot()
    pausing = (f"pauses the print after {args.pause_after} problem verdicts without an OK"
               if args.pause_after else "never pauses the print")
    if not agent and not CHECKS.get("enabled"):
        pausing = "never pauses the print"
    elif args.pause_after and p["signed"]:
        pausing = "can't pause the print, because the printer's Developer Mode is off"
    if agent:
        judging = f"a still every {args.every // 60} min, judged by AI ({args.model})"
    else:
        judging = ("judged only by the checks without AI" if CHECKS.get("enabled")
                   else "printer errors only, with no AI review")
    said = (f"Watching {task} on the {MODEL}: {judging}; {pausing}.", where(p))
    telegram(" ".join(x for x in said if x), jpeg, PAGE and page_link())
    log(f"print started: {task}")
    final = FinishStill()
    final.start()
    problems = queue.Queue()
    checks = start_checks(problems, args.record and Path(args.record).expanduser()
                          / f"{datetime.datetime.now():%Y%m%d-%H%M%S}")
    note = ""  # what the AI review should know besides the layer
    halted, pressed = False, None  # the printer is paused; when this paused it
    earlier, strikes, unclear, errors, told = None, 0, 0, 0, set()
    last_check, last_jpeg, blind, gone = 0.0, None, 0, None
    while True:
        p = printer()
        if p["status"] is not None:
            gone = None
        elif gone is None:
            gone = time.time()
        elif gone and time.time() - gone > GONE:
            gone = 0  # told
            telegram(f"The print monitor can't reach the {MODEL} ({PRINTER.why()}), so it isn't "
                     f"watching {task}.")
        changed = p["status"] in ("running", "pause") and p["task"] != task
        if changed or p["status"] in ("finish", "failed", "idle"):
            final.over.set()
            if checks:
                checks.over.set()
            final.join(30)
            if changed:
                log("printer task changed, watching the new print afresh")
                return
            if p["status"] == "finish":
                jpeg = final.jpeg or snapshot()
                if jpeg:
                    save(jpeg, "finish")
                telegram(f"{task} finished on the {MODEL}.", jpeg)
            else:
                telegram(f"{task} on the {MODEL} ended: {p['status']}.", snapshot())
            log(f"print ended: {p['status']}")
            return
        if p["status"] != "running":
            unclear = errors = blind = 0
        if p["status"] == "pause":
            if pressed and not halted:
                telegram(f"The {MODEL} reports that {task} is paused.")
            halted = True
        elif p["status"] == "running" and halted:
            # Whoever paused it: start counting again, and pause again if needed.
            log("resumed after a pause")
            halted, pressed, strikes = False, None, 0
            earlier, note = snapshot(), f" {RESUMED}"
            last_check = time.time()
        elif p["status"] == "running" and pressed and time.time() - pressed > PAUSE_TAKES:
            telegram(f"Sent a pause, but the {MODEL} still says that it is printing {task}.")
            log("the pause didn't take")
            pressed = None
        codes = [c for c in (p["error"], *p["health"].split(", ")) if c]
        if set(codes) - told:
            telegram(f"The {MODEL} reports an error on {task}: {', '.join(codes)}. {where(p)}",
                     snapshot())
            log(f"printer error: {p}")
            told.update(codes)
        rare = checks and checks.working() and not strikes
        every = args.every if rare else min(args.every, OFTEN)
        if agent and p["status"] == "running" and time.time() - last_check >= every:
            last_check = time.time()
            jpeg = snapshot()
            # A live camera never gives the same JPEG twice, so an identical one is
            # frozen.
            if jpeg is None or jpeg == last_jpeg:
                unclear = errors = 0
                blind += 1
                log(f"layer {p['layer']}/{p['layers']}: no fresh still "
                    f"({'none' if jpeg is None else 'same as the last'})")
                if blind == BLIND_CHECKS:
                    telegram(f"The print monitor has had no fresh camera still for "
                             f"{blind} checks, so it can't see {task}. Check whether "
                             f"other programs are using the camera. {where(p)}")
            else:
                blind, last_jpeg = 0, jpeg
                status, reason = judge(jpeg, earlier, cover(), args.part,
                                       where(p) + skipped_note() + note, args.model, agent)
                save(jpeg, status)
                log(f"layer {p['layer']}/{p['layers']}: {status}: {reason}")
                on_page(f"AI review, layer {p['layer']}: {status}: {reason}")
                if status == "ok":
                    earlier, strikes, unclear, errors = jpeg, 0, 0, 0
                elif status == "problem":
                    unclear = errors = 0
                    strikes += 1
                    if strikes in (1, 2) or strikes % 5 == 0:
                        telegram(f"Possible failure on {task} ({strikes} check"
                                 f"{'s' if strikes > 1 else ''} without an OK): {reason} "
                                 f"{where(p)}", jpeg)
                    if args.pause_after and strikes >= args.pause_after and not pressed:
                        pressed = pause(task, p)
                elif status == "unclear":
                    errors = 0
                    # The first few millimeters are too thin to see from the camera.
                    if (p["layer"] or 0) >= EARLY_LAYERS:
                        unclear += 1
                    if unclear == 3:
                        telegram(f"Three stills in a row of {task} were unclear: "
                                 f"{reason}", jpeg)
                else:
                    unclear = 0
                    errors += 1
                    if errors == 3:
                        telegram(f"The print monitor can't get a judgment: {reason}")
        try:
            found = problems.get(timeout=POLL)
        except queue.Empty:
            continue
        p = printer()
        if p["status"] != "running":
            continue
        if agent:
            status, reason = judge(None, None, cover(), args.part,
                                   where(p) + skipped_note() + note, args.model, agent, found)
            save(found.jpeg, f"found-{status}")
            review = f"{found.what}. AI review: {status}: {reason}"
            log(f"layer {p['layer']}/{p['layers']}: {review}")
            on_page(f"The checks, layer {p['layer']}: {review}")
            if status == "ok":
                continue
            says = dict(problem=f"The AI review agrees: {reason}",
                        unclear=f"The AI review can't tell: {reason}",
                        error="The AI review couldn't be run.")[status]
        else:  # as the checks found it
            status, says = "problem", ""
            save(found.jpeg, "found")
            log(f"layer {p['layer']}/{p['layers']}: {found.what}")
            on_page(f"The checks, layer {p['layer']}: {found.what}.")
        said = (f"Possible failure on {task}: {found.what}.", says, where(p))
        telegram(" ".join(x for x in said if x), found.jpeg)
        if status == "unclear":
            continue
        strikes, last_check = strikes + 1, time.time()
        if args.pause_after and not pressed and (found.failed or strikes >= args.pause_after):
            pressed = pause(task, p)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--part", default=None,
                    help="what is printing, as the AI review should picture it (optional: "
                         "it also gets the slicer's preview of the plate)")
    ap.add_argument("--every", type=int, default=180,
                    help="seconds between the AI review's looks at a still")
    ap.add_argument("--model", default="sonnet", help="the AI agent's model")
    ap.add_argument("--pause-after", type=int, default=2,
                    help="press Pause after this many problem verdicts without an OK (0: never)")
    ap.add_argument("--record", metavar="FOLDER",
                    help="with the checks on every still: keep the stills of each print in "
                         "a folder of its own in here, for replay.py and overlay.py")
    ap.add_argument("--once", action="store_true",
                    help="one look by the AI review now, printed, with no alerts")
    ap.add_argument("--no-ai", action="store_true",
                    help="no AI review: only the checks without AI judge the stills")
    ap.add_argument("--config", default=str(CONFIG), help="the settings file")
    args = ap.parse_args()
    load_config(args.config)
    agent = None
    if args.once and args.no_ai:
        sys.exit("--once runs the AI review, so it can't be used with --no-ai")
    if not args.no_ai:
        agent = find_claude()
        if agent is None:
            sys.exit("can't find the claude CLI, which the AI review runs "
                     "(--no-ai: watch without it)")
    STATE.mkdir(parents=True, exist_ok=True)
    if not args.once:
        start_page()
    (once if args.once else serve)(args, agent)


if __name__ == "__main__":
    main()
