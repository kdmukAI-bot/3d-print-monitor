"""The checks that need no AI, on every still of the print in progress. Runs in a thread
beside the monitor (monitor.py, with [checks] on in the settings) and hands it what
they find.
"""
import csv
import io
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

import empty_plate
import overlay
import monitor
import toolhead
import toolpath
from camera import Camera
from checks import Checks
from job import Job

BETWEEN = 0.5  # s to wait for a new still
JOB_TRIES, JOB_EVERY = 30, 20  # times and s to wait for the job's G-code
QUIET = 600  # s between two reports of something out of place, not of a failed part
ALIVE = 120  # s without a judged still before the checks count as not working


@dataclass
class Problem:
    what: str  # in words, for the alert and for the AI review
    jpeg: bytes  # the alert's picture
    failed: bool  # a part is down, not only something out of place


def fetch_job():
    """The current job's G-code. At a print's start, the printer may not have all of it
    yet, or may still report the last job's layers."""
    for _ in range(JOB_TRIES):
        try:
            with tempfile.NamedTemporaryFile(suffix=".gcode") as f:
                f.write(monitor.PRINTER.job())
                f.flush()
                return toolpath.read_text(f.name)
        except (OSError, EOFError, ValueError) as e:
            monitor.log(f"no G-code for the checks yet: {e}")
        time.sleep(JOB_EVERY)
    raise ValueError("no G-code for this print")


def for_page(look):
    """What the live page needs of a checks.Look (composite.look_of), or None."""
    if look is None:
        return None
    marked = bool(look.marks.any())
    return dict(scores=dict(look.scores), gone=sorted(look.gone), skipped=sorted(look.skipped),
                failed=sorted(look.failed), marks=np.packbits(look.marks) if marked else None,
                marked=marked, time=look.time)


class LiveChecks(threading.Thread):
    def __init__(self, camera, library, plates, found, record=None):
        """plates: the folder of empty plates' libraries; found: the queue.Queue to put
        each Problem in; record: a folder to keep every still in, as a recording for
        replay.py."""
        super().__init__(daemon=True)
        self.camera, self.library, self.plates, self.found = camera, library, plates, found
        self.record = Path(record) if record else None
        self.over, self.judged, self.skip = threading.Event(), 0.0, []

    def working(self):
        return self.is_alive() and time.time() - self.judged < ALIVE

    def run(self):
        page = monitor.PAGE
        if page:
            page.checks_stopped(None)
        try:
            self.check()
        except Exception as e:  # the monitor then runs the AI review more often
            monitor.log(f"the checks on every still stopped: {e!r}")
            if page:
                page.checks_stopped(str(e).strip() or type(e).__name__)
        finally:
            if page:
                page.end()

    def check(self):
        text = fetch_job()
        job = Job(text, Camera.load(self.camera))
        page = monitor.PAGE
        if page:
            p = monitor.PRINTER.state()
            page.begin(text, p["task"], job.checked, job.names, self.camera, self.library, p["layer"])
        plate = empty_plate.EmptyPlate.of_job(job, self.plates)
        if plate is None:
            monitor.log("no stills of this job's plate when empty: shadows may raise false alarms")
        checks = Checks(job, toolhead.Library.load(self.library), plate)
        drawing, history = overlay.Overlay(job), overlay.History(job)
        monitor.log(f"checking every still for: {', '.join(job.checked)}")
        waiting, told = [], 0.0  # waiting: problems whose picture needs an open view
        for now, jpeg, layer, status, stage in self.stills():
            image = Image.open(io.BytesIO(jpeg)).convert("RGB")
            if self.record:
                self.keep(jpeg, now, layer, status, stage)
            if page:  # before the checks, which take a while
                page.still(now, jpeg, layer, status, stage, self.skip)
            look = checks.add(image, now, layer, status, stage, self.skip)
            if page:
                page.judged(now, for_page(look))
            if status == "pause":
                waiting, told = [], 0.0
            if look is None:
                continue
            self.judged = time.time()
            number = history.add(look)
            if look.failed or look.strange and now - told > QUIET:
                waiting.append((number, self.describe(look), bool(look.failed)))
                told = now
                monitor.log(f"layer {layer}: {waiting[-1][1]}")
            for w in list(waiting):
                after = history.after(w[0])
                if after is not None:
                    out = io.BytesIO()
                    overlay.alert(drawing, history, w[0], after).save(out, "JPEG", quality=90)
                    self.found.put(Problem(w[1], out.getvalue(), w[2]))
                    waiting.remove(w)

    def describe(self, look):
        if look.failed:
            names = ", ".join(sorted(look.failed))
            return f"part{'s' * (len(look.failed) > 1)} no longer standing where expected: {names}"
        return "filament where none should be"

    def stills(self):
        """(time, JPEG, layer, status, stage) for each new still, until the print is
        over."""
        last = None
        while not self.over.is_set():
            p, jpeg = monitor.PRINTER.state(), monitor.snapshot()
            layer, self.skip = p["layer"], p["skipped"]
            if jpeg is None or jpeg == last or layer is None:
                self.over.wait(BETWEEN if jpeg else 10)
                continue
            last = jpeg
            yield time.time(), jpeg, layer, p["status"], p["stage"]

    def keep(self, jpeg, now, layer, status, stage):
        """Add a still to the recording."""
        self.record.mkdir(parents=True, exist_ok=True)
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f".{int(now % 1 * 1000):03d}.jpg"
        (self.record / name).write_bytes(jpeg)
        table = self.record / "frames.csv"
        new = not table.exists()
        with open(table, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(("file", "time", "layer", "status", "stage", "skipped"))
            w.writerow((name, f"{now:.3f}", layer, status, stage, " ".join(map(str, self.skip))))
