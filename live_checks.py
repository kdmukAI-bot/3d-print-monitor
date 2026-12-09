"""The checks that need no AI, on every still of the print in progress. Runs in a thread
beside the watcher (print_watch.py, with [checks] on in the settings) and hands it what
they find.
"""
import csv
import io
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

import overlay
import print_watch as pw
import toolhead
import toolpath
from camera import Camera
from checks import Checks
from job import Job

BETWEEN = 0.5  # s to wait for a new still
SKIPPED_EVERY = 15  # s between looks at which objects the printer is skipping
JOB_TRIES, JOB_EVERY = 30, 20  # times and s to wait for the job's G-code
QUIET = 600  # s between two reports of something out of place, not of a failed part
ALIVE = 120  # s without a judged still before the checks count as not working


@dataclass
class Problem:
    what: str  # in words, for the alert and for Claude
    jpeg: bytes  # the alert's picture
    failed: bool  # a part is down, not only something out of place


def fetch_job(layers):
    """The current job's G-code from Home Assistant, once it has the printer's number of
    layers: until the download is done, the last job's is there."""
    for _ in range(JOB_TRIES):
        try:
            with tempfile.NamedTemporaryFile(suffix=".gcode") as f:
                f.write(pw.fetch_gcode())
                f.flush()
                text = toolpath.read_text(f.name)
            if f"; total layer number: {layers}" in text or f"/{layers}\n" in text:
                return text
        except (OSError, ValueError) as e:
            pw.log(f"no G-code for the checks yet: {e}")
        time.sleep(JOB_EVERY)
    raise ValueError("Home Assistant has no G-code with the printer's number of layers")


class LiveChecks(threading.Thread):
    def __init__(self, camera, library, found, record=None):
        """found: the queue.Queue to put each Problem in; record: a folder to keep every
        still in, as a recording for replay.py."""
        super().__init__(daemon=True)
        self.camera, self.library, self.found = camera, library, found
        self.record = Path(record) if record else None
        self.over, self.judged, self.skip, self.asked = threading.Event(), 0.0, [], 0.0

    def working(self):
        return self.is_alive() and time.time() - self.judged < ALIVE

    def run(self):
        try:
            self.check()
        except Exception as e:  # the watcher then goes back to asking Claude more often
            pw.log(f"the checks on every still stopped: {e!r}")

    def check(self):
        layers = int(float(pw.state("sensor", "total_layer_count")))
        job = Job(fetch_job(layers), Camera.load(self.camera))
        checks = Checks(job, toolhead.Library.load(self.library))
        drawing, history = overlay.Overlay(job), overlay.History(job)
        pw.log(f"checking every still for: {', '.join(job.checked)}")
        waiting, told = [], 0.0  # waiting: problems whose picture needs an open view
        for now, jpeg, layer, status, stage in self.stills():
            image = Image.open(io.BytesIO(jpeg)).convert("RGB")
            if self.record:
                self.keep(jpeg, now, layer, status, stage)
            look = checks.add(image, now, layer, status, stage, self.skip)
            if status == "pause":
                waiting, told = [], 0.0
            if look is None:
                continue
            self.judged = time.time()
            number = history.add(look)
            if look.failed or look.strange and now - told > QUIET:
                waiting.append((number, self.describe(look), bool(look.failed)))
                told = now
                pw.log(f"layer {layer}: {waiting[-1][1]}")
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
            layer, status, stage = (pw.state("sensor", n) for n in
                                    ("current_layer", "print_status", "current_stage"))
            if time.time() - self.asked > SKIPPED_EVERY:
                self.skip, self.asked = pw.skipped_objects(self.skip), time.time()
            jpeg = pw.snapshot()
            try:
                layer = int(float(layer))
            except (TypeError, ValueError):
                layer = None
            if jpeg is None or jpeg == last or layer is None:
                self.over.wait(BETWEEN if jpeg else 10)
                continue
            last = jpeg
            yield time.time(), jpeg, layer, status, stage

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
