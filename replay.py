#!/usr/bin/env python3
"""Run the checks on a recorded print, and say what they find.

    replay.py JOB.gcode.3mf RECORDING --camera camera.json [--from HHMMSS] [--to HHMMSS]

A recording is a folder of stills with a frames.csv: file, time (seconds since 1970),
layer, status, and stage for each, and skipped, the label IDs of the objects being
skipped, separated by spaces (it can be left out).
"""
import argparse
import csv
import math
import time
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image

import checks
import empty_plate
import toolhead
import toolpath
from camera import Camera
from job import Job


def moment(folder, clock):
    """When it was a time of day, HHMMSS, during a recording, which may run past midnight,
    in seconds since 1970. If it never was, the last time before the recording."""
    times = [float(r["time"]) for r in csv.DictReader(open(Path(folder) / "frames.csv"))]
    start = datetime.fromtimestamp(times[0])
    at = datetime.combine(start, datetime.strptime(clock, "%H%M%S").time())
    if at < start:
        at += timedelta(days=1)
    if at.timestamp() > times[-1]:
        at -= timedelta(days=1)
    return at.timestamp()


def recording(folder, first=0, last=math.inf):
    """(row, time, layer, label IDs being skipped) for each still of a recording from one
    time to before another, in seconds since 1970."""
    for r in csv.DictReader(open(Path(folder) / "frames.csv")):
        t = float(r["time"])
        if r["layer"].isdigit() and first <= t < last:
            yield r, t, int(r["layer"]), [int(i) for i in (r.get("skipped") or "").split()]


def looks(job, lib, folder, first=0, last=math.inf, plate=None):
    """(row, what the checks made of it, or None) for each still of a recording, from one
    time to before another. plate: as checks.Checks's."""
    c = checks.Checks(job, lib, plate)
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
    ap.add_argument("--plates", default=str(empty_plate.FOLDER),
                    help="the folder of empty plates' libraries (empty_plate.py)")
    return ap


def main():
    ap = arguments(__doc__)
    ap.add_argument("--from", dest="first", metavar="HHMMSS")
    ap.add_argument("--to", dest="last", metavar="HHMMSS")
    args = ap.parse_args()
    first = moment(args.recording, args.first) if args.first else 0
    last = moment(args.recording, args.last) + 1 if args.last else math.inf
    job = Job(toolpath.read_text(args.gcode), Camera.load(args.camera))
    lib = toolhead.Library.load(args.toolhead)
    plate = empty_plate.EmptyPlate.of_job(job, args.plates)
    print("parts:", ", ".join(job.checked), flush=True)
    if plate is None:
        print("no stills of this job's plate when empty")
    total = judged = marked = 0
    for r, look in looks(job, lib, args.recording, first, last, plate):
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
