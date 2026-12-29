"""A web page that shows the print in progress, served by the monitor (monitor.py, with
[page] on in the settings): the camera's latest still, the synthetic view (the print from
its G-code alone), the composite (the X-ray view of the time-lapse), and the print's
details, all updating by themselves.

The synthetic view and the composite are drawn only while the page is open somewhere: the
page asks for the monitor's status about once a second, and with no request for a few
seconds, nothing is drawn. A browser stops asking while the page's tab is hidden. A
request for the status with ?watch=0 doesn't count: it is for other pages that follow the
print, such as a dashboard card, without starting the drawing. Two pictures are drawn
whether or not anyone watches: the synthetic view as a print starts, so there is always
one to show, and both views of the last still as it ends.

The drawing is done by composite.py, in a process of its own that lives as long as the
print. It needs the checks (live_checks.py), which hand this every still with what they
made of it, and the C renderer (render_fast.py). Without them, the page shows the camera's
stills and the print's details only.

Standard library only: composite.py has the rest.
"""
import collections
import dataclasses
import http.server
import json
import pickle
import select
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
PAGE = HERE / "live_page.html"
WATCHING = 5.0  # s since the page last asked, for someone to count as watching
BEHIND = 10.0  # s: a view this far behind the newest still is out of date
# s of stills kept for the drawing to catch up with the toolhead (progress.SPAN)
KEPT = 30.0
EVENTS = 12  # events kept for the page
# s between stills fetched for the page when the checks don't hand them over
CAMERA_EVERY = 1.5
FED = 5.0  # s without a still from the checks before the page fetches its own
LOADS, DRAWS = 180, 90  # s to wait for the drawing to load a job, and to draw
RETRY = 60  # s before starting the drawing again after it failed


@dataclasses.dataclass
class Picture:
    jpeg: bytes
    n: int  # counts up with each new picture of its kind
    time: float  # when the still that it shows was taken
    layer: int | None  # the printer's layer then


@dataclasses.dataclass
class Still:
    n: int
    time: float
    layer: int
    skip: list  # label IDs being skipped
    jpeg: bytes
    printing: bool  # running, at the printing stage
    look: dict | None  # what the checks made of it (LiveChecks), or None


def send(pipe, message):
    data = pickle.dumps(message, pickle.HIGHEST_PROTOCOL)
    pipe.write(struct.pack(">Q", len(data)) + data)
    pipe.flush()


def receive(pipe, timeout):
    """composite.py's next answer, or None if it ended or took too long."""
    if not select.select([pipe], [], [], timeout)[0]:
        return None
    head = pipe.read(8)
    if len(head) < 8:
        return None
    n = struct.unpack(">Q", head)[0]
    data = pipe.read(n)
    return pickle.loads(data) if len(data) == n else None


class Drawer:
    """composite.py, running."""

    def __init__(self, job, log_file):
        """job: what composite.serve's first request needs."""
        self.proc = subprocess.Popen([sys.executable, str(HERE / "composite.py")], cwd=HERE,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log_file)
        send(self.proc.stdin, job)
        self.ready = receive(self.proc.stdout, LOADS)
        if not self.ready:
            self.stop()
            raise OSError("the drawing didn't start: see composite.log")

    def ask(self, request):
        """composite.py's answer to a request. Raises OSError if it gave none."""
        try:
            send(self.proc.stdin, request)
            answer = receive(self.proc.stdout, DRAWS)
        except (OSError, ValueError, pickle.UnpicklingError) as e:
            raise OSError(f"the drawing stopped: {e}") from e
        if answer is None:
            raise OSError("the drawing gave no answer: see composite.log")
        return answer

    def stop(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(10)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()


class Page:
    def __init__(self, host, port, printer, log, state_dir, checks=True):
        """printer: monitor's printer.Printer; log: monitor's log; state_dir: where the
        drawing's own log goes; checks: whether the checks run, which the views need."""
        self.printer, self.log, self.state_dir, self.checks = printer, log, Path(state_dir), checks
        self.lock, self.wake = threading.Lock(), threading.Condition()
        self.seen = -1e9  # time.monotonic() when the page last asked
        self.fed = -1e9  # when the checks last handed over a still
        self.camera = self.synthetic = self.composite = None  # Pictures
        self.stills = collections.deque()  # the last KEPT seconds' Stills
        self.count, self.sent = 0, 0  # Stills had; the last one sent to the drawing
        self.look = None  # the last still's look that the checks made something of
        # paused: the layer of a pause, until a still of a later layer; and whether
        # self.look is from before the last pause
        self.paused, self.stale = None, False
        self.events = collections.deque(maxlen=EVENTS)
        self.job = None  # composite.serve's first request, while a print is watched
        self.task, self.parts, self.names, self.started, self.why = None, [], {}, None, None
        self.stopped = None  # why this print's checks stopped, in words
        self.drawer, self.failed = None, -1e9
        # start_view: the layer for the start's view, while it is wanted
        self.start_view, self.finish = None, False
        self.server = http.server.ThreadingHTTPServer((host, port), self.handler())
        self.server.daemon_threads = True

    def start(self):
        for target in (self.server.serve_forever, self.draw, self.fetch):
            threading.Thread(target=target, daemon=True).start()
        return self

    @property
    def watching(self):
        return time.monotonic() - self.seen < WATCHING

    # What the monitor tells the page.

    def event(self, text):
        """Something for the page's list: an alert, the AI review's verdict, or the print's
        start or end."""
        with self.lock:
            self.events.append((time.time(), text))

    def begin(self, gcode, task, parts, names, camera, library, layer=None):
        """A print is being watched: gcode is its text; parts, the names of the parts that
        the checks judge; names, {label ID: name}; camera and library, the files for the
        checks; layer, the printer's, if known."""
        with self.lock:
            self.job = dict(gcode=gcode, camera=str(camera), library=str(library), lights=None,
                            threads=None)
            self.task, self.parts, self.names, self.started = task, list(parts), dict(names), time.time()
            self.synthetic = self.composite = self.look = None
            self.paused, self.stale = None, False
            self.stills.clear()
            self.start_view, self.finish = max(1, layer or 1), False
        with self.wake:
            self.wake.notify_all()

    def checks_stopped(self, why):
        """The checks on this print's stills stopped, so it gets no views: why, in
        words, or None as a print's checks start."""
        with self.lock:
            self.stopped = why

    def still(self, now, jpeg, layer, status, stage, skip):
        """A still that the checks took, before they judge it (judged). Like the checks,
        the drawing takes a still only while the stage is "printing", and after a pause
        only from the next layer on: until then the bed is a few millimeters low, as the
        nozzle heats again, with the status already back to "running"."""
        with self.lock:
            self.count += 1
            self.fed = time.monotonic()
            self.camera = Picture(jpeg, self.count, now, layer)
            if status == "pause":
                self.paused, self.stale = layer, True
            printing = ((status, stage) == ("running", "printing") and layer >= 1
                        and self.paused != layer)
            if printing:
                self.paused = None
            self.stills.append(Still(self.count, now, layer, list(skip), jpeg, printing, None))
            while self.stills and self.stills[0].time < now - KEPT:
                self.stills.popleft()
        with self.wake:
            self.wake.notify_all()

    def judged(self, now, look):
        """What the checks made of the still taken at a time, as composite.look_of wants
        it, or None if they made nothing of it."""
        if look is None:
            return
        with self.lock:
            self.look, self.stale = look, False
            for s in reversed(self.stills):
                if s.time == now:
                    s.look = look
                    break

    def end(self):
        """The print is over: draw its last still once more, then let the drawing go."""
        with self.lock:
            self.finish = True
        with self.wake:
            self.wake.notify_all()

    # The drawing.

    def wanted(self):
        """The next request for the drawing, or None. Called with the lock held."""
        if self.job is None:
            return None
        if self.start_view:
            return dict(kind="start", layer=self.start_view)
        printing = [s for s in self.stills if s.printing]
        if not printing or printing[-1].n <= self.sent:
            return None
        newest = printing[-1]
        if not (self.watching or self.finish and (self.composite is None or self.composite.time < newest.time)):
            return None
        stills = [s for s in printing if s.n > self.sent and s.time >= newest.time - KEPT]
        # Until the checks have judged the newest still, the last one they judged stands
        # in, without its marks if it is from before a pause: what they marked may have
        # been taken away.
        stand_in = dict(self.look or {}, **(dict(marks=None, marked=False) if self.stale else {}))
        look = dict(newest.look or stand_in, time=newest.time, layer=newest.layer)
        return dict(kind="draw", look=look, stills=[dict(n=s.n, time=s.time, layer=s.layer, skip=s.skip,
                                                         jpeg=s.jpeg) for s in stills])

    def draw(self):
        """Keep the drawing busy while it is wanted."""
        log_file = None
        while True:
            with self.wake:
                self.wake.wait(1.0)
            with self.lock:
                request, job, finish = self.wanted(), self.job, self.finish
            resting = time.monotonic() - self.failed < RETRY
            if finish and (request is None or resting and self.drawer is None):
                self.drop()
                continue
            if request is None or resting:
                continue
            try:
                if self.drawer is None:
                    log_file = log_file or open(self.state_dir / "composite.log", "ab", buffering=0)
                    self.drawer = Drawer(job, log_file)
                    self.why = None
                    self.log(f"the live page's drawing started ({self.drawer.ready['took']:.0f} s); "
                             f"lights: {Path(self.drawer.ready['lights']).name}")
                answer = self.drawer.ask(request)
            except OSError as e:
                if str(e) != self.why:
                    self.log(f"the live page can't draw: {e}")
                self.why, self.failed = str(e), time.monotonic()
                if self.drawer:
                    self.drawer.stop()
                    self.drawer = None
                continue
            self.take(request, answer)

    def take(self, request, answer):
        with self.lock:
            if request["kind"] == "start":
                self.start_view = None
            else:
                self.sent = max(self.sent, *(s["n"] for s in request["stills"]))
            if "error" in answer:
                self.why = f"drawing failed: {answer['error']}"
                self.log(f"the live page's drawing failed: {answer['error']}")
                return
            self.why = None
            for kind in ("synthetic", "composite"):
                if answer.get(kind):
                    old = getattr(self, kind)
                    setattr(self, kind, Picture(answer[kind], (old.n if old else 0) + 1, answer["time"],
                                                answer["layer"]))

    def drop(self):
        """Let the drawing go, at the end of a print."""
        with self.lock:
            self.job, self.finish = None, False
        if self.drawer:
            self.drawer.stop()
            self.drawer = None

    def fetch(self):
        """Stills for the page when the checks don't hand any over: between prints, or
        with the checks off. Only while someone watches."""
        while True:
            time.sleep(CAMERA_EVERY)
            if not self.watching or time.monotonic() - self.fed < FED:
                continue
            try:
                jpeg = self.printer.still()
            except OSError:
                jpeg = None
            if jpeg is None:
                continue
            with self.lock:
                if self.camera is None or self.camera.jpeg != jpeg:
                    self.count += 1
                    self.camera = Picture(jpeg, self.count, time.time(), self.printer.state()["layer"])

    # The page.

    def status(self):
        """Everything the page shows but the pictures, as a dict for JSON."""
        p = self.printer.state()
        with self.lock:
            new_task = (self.task is not None and p["status"] in ("running", "pause", "prepare", "init")
                        and p["task"] not in (None, "a print", self.task))
            names, why = ({} if new_task else self.names), self.why
            if why is None and not self.checks and p["status"] == "running":
                why = "The views are drawn only with the checks on ([checks] in the settings)."
            if why is None and self.stopped and p["status"] in ("running", "pause"):
                why = f"No views for this print: the checks stopped ({self.stopped})."
            cam = self.camera
            # Out of date only while there is a still to draw: printing, and not after a
            # pause until the next layer (still).
            printing = (p["status"] == "running" and p["stage"] == "printing"
                        and self.job is not None and bool(self.stills) and self.stills[-1].printing)
            pictures = {}
            for kind in ("camera", "synthetic", "composite"):
                pic = None if new_task and kind != "camera" else getattr(self, kind)
                late = kind != "camera" and printing and (
                    pic is None or cam is None or (pic.layer or 0) < (cam.layer or 0)
                    or cam.time - pic.time > BEHIND)
                pictures[kind] = (dict(n=pic.n, time=pic.time, layer=pic.layer, late=late) if pic
                                  else dict(n=0, late=late))
            look = {} if new_task else self.look or {}
            gone, skipped = set(look.get("gone") or ()), set(look.get("skipped") or ())
            parts = []
            for name in [] if new_task else self.parts:
                score = (look.get("scores") or {}).get(name)
                state = ("skipped" if name in skipped else "failed" if name in gone
                         else "not judged yet" if score is None else "in place")
                parts.append(dict(name=name, state=state))
            return dict(
                now=time.time(),
                printer=dict(p, skipped=[names.get(i, str(i)) for i in p["skipped"]] if p["skipped"] else []),
                task=p["task"] if new_task else self.task or p["task"],
                started=None if new_task else self.started, parts=parts,
                out_of_place=bool(look.get("marked")), checked=look.get("time"),
                events=[dict(time=t, text=x) for t, x in reversed(self.events)],
                pictures=pictures, drawing=not new_task and self.job is not None and why is None, why=why)

    def handler(self):
        page = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                path = url.path
                if path == "/":
                    self.reply(PAGE.read_bytes(), "text/html; charset=utf-8")
                elif path == "/status":
                    if urllib.parse.parse_qs(url.query).get("watch") != ["0"]:
                        page.seen = time.monotonic()
                        with page.wake:
                            page.wake.notify_all()
                    self.reply(json.dumps(page.status()).encode(), "application/json")
                elif path in ("/camera.jpg", "/synthetic.jpg", "/composite.jpg"):
                    pic = getattr(page, path[1:-4])
                    if pic is None:
                        self.send_error(404)
                    else:
                        self.reply(pic.jpeg, "image/jpeg")
                else:
                    self.send_error(404)

            def reply(self, body, kind):
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        return Handler
