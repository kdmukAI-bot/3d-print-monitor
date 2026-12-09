#!/usr/bin/env python3
"""Run the checks on a recorded print, and say what they find.

    replay.py JOB.gcode.3mf RECORDING --camera camera.json [--from HHMMSS] [--to HHMMSS]

A recording is a folder of stills with a frames.csv: file, time (seconds since 1970),
layer, status, and stage for each, and skipped, the label IDs of the objects being
skipped, separated by spaces (it can be left out).
"""
import argparse
import csv
import time
from pathlib import Path

from PIL import Image

import checks
import toolhead
import toolpath
from camera import Camera
from job import Job


def recording(folder, first="000000", last="999999"):
    """(row, time, layer, label IDs being skipped) for each still of a recording taken
    between two times of day."""
    for r in csv.DictReader(open(Path(folder) / "frames.csv")):
        t = float(r["time"])
        if r["layer"].isdigit() and first <= time.strftime("%H%M%S", time.localtime(t)) <= last:
            yield r, t, int(r["layer"]), [int(i) for i in (r.get("skipped") or "").split()]


def looks(job, lib, folder, first="000000", last="999999"):
    """(row, what the checks made of it, or None) for each still of a recording."""
    c = checks.Checks(job, lib)
    for r, t, layer, skip in recording(folder, first, last):
        try:
            image = Image.open(Path(folder) / r["file"]).convert("RGB")
        except OSError:  # cut short when the recording stopped
            continue
        yield r, c.add(image, t, layer, r["status"], r["stage"], skip)


def arguments(doc):
    ap = argparse.ArgumentParser(description=doc.split("\n\n")[0])
    ap.add_argument("gcode", help="the job's G-code (.gcode or .gcode.3mf)")
    ap.add_argument("recording", help="the folder of stills, with its frames.csv")
    ap.add_argument("--camera", required=True, help="the fitted camera (camera.json)")
    ap.add_argument("--toolhead", default=str(toolhead.LIBRARY),
                    help="the toolhead library (toolhead.py build)")
    return ap


def main():
    ap = arguments(__doc__)
    ap.add_argument("--from", dest="first", default="000000", metavar="HHMMSS")
    ap.add_argument("--to", dest="last", default="999999", metavar="HHMMSS")
    args = ap.parse_args()
    job = Job(toolpath.read_text(args.gcode), Camera.load(args.camera))
    lib = toolhead.Library.load(args.toolhead)
    print("parts:", ", ".join(job.checked), flush=True)
    total = judged = marked = 0
    for r, look in looks(job, lib, args.recording, args.first, args.last):
        total += 1
        if look is None:
            continue
        judged, marked = judged + 1, marked + bool(look.marks.any())
        when = f"{time.strftime('%H:%M:%S', time.localtime(look.time))}, layer {r['layer']}"
        if look.failed:
            print(f"{when}: failed: {', '.join(sorted(look.failed))}", flush=True)
        if look.strange:
            print(f"{when}: something out of place ({look.marks.sum()} pixels)", flush=True)
    print(f"{judged} of {total} stills judged; something was out of place in {marked}")


if __name__ == "__main__":
    main()
