#!/usr/bin/env python3
"""The camera's calibration run: a marker print, then stills at known bed heights and,
separately, at known toolhead positions, taken through Home Assistant.

    calibrate.py markers -o markers.stl   # the marker model, to slice and print
    calibrate.py heights [--go]           # after the marker print: the bed steps down
    calibrate.py toolhead [--go]          # the bed at its lowest, the toolhead's grid
    calibrate.py blur [--go]              # then: fast sweeps, frames taken throughout

The markers are white posts, 8 mm across and 5 mm tall, on an 11 x 11 grid over the
printable area, less the posts in or near the P1S's excluded front-left corner (X 0 to
18, Y 0 to 28; the camera never sees it anyway). Slice it with no brim and without
arranging it. OrcaSlicer keeps the model where the STL puts it, but its P1S profile
offsets the extruder 2 mm in Y (extruder_offset 0x2), so the G-code lays everything 2 mm
in front of where the model sits. The STL therefore places each post 2 mm behind its
target, and the posts land in the G-code at X and Y 8 to 248, 24 mm apart, the front row
clear of the start G-code's prime line along Y 1 to 1.5. The fit reads the posts'
positions from the sliced G-code in any case.

Without --go, a phase only prints what it would send. With --go it needs the printer
idle, turns the chamber light on, and sends one G-code line at a time through
ha-bambulab's send_command action. A move shows in the camera's frames 2 to 3 s after
it's sent (one frame a second, and a lag), so after each move the script waits for a
frame that differs from the previous still, then keeps the second of two fresh frames
that agree. A move that never shows (the bed out of view, say) is logged as such.
Stills are named by the commanded position, with a log.jsonl beside them, under
~/.local/share/print-watch/calibration/.

The heights phase moves only the bed, never closer to the nozzle than --min-z (8 mm by
default, which clears the posts wherever the toolhead is). The toolhead phase first
lowers the bed to its lowest, then moves the toolhead over a grid (quarter-inch steps
by default); --resume continues an interrupted grid. No toolhead move ends in or crosses
the front-left corner the slicer excludes from printing (see KEEP_OUT): the toolhead's
front cover hits the frame there.

The blur phase, run after the toolhead grid, sweeps the toolhead back and forth along X,
along Y, and on both diagonals, across the whole plate (the lines nearest the camera
included), at 100, 250, and 500 mm/s, recording every frame as it goes. A frame can't be
tied to a point mid-move, and needn't be: the test is whether the still library places a
blurred toolhead on its sweep's line, and how far the blur reaches. Afterward it revisits
three grid points, so the stills show whether a fast sweep cost the motors steps. The
toolhead and blur phases set the motors' current to what Bambu's start G-code uses for
printing, and back to what its end G-code leaves, when they finish.
"""
import argparse
import datetime
import hashlib
import io
import json
import re
import struct
import sys
import threading
import time
from pathlib import Path

import numpy as np
from PIL import Image

import print_watch as pw

OUT = Path.home() / ".local" / "share" / "print-watch" / "calibration"
POST_D, POST_H = 8.0, 5.0  # mm
GRID = np.arange(8.0, 249.0, 24.0)  # post centers in the G-code, mm
SLICER_Y = -2.0  # where the G-code lands relative to the model, mm (extruder_offset)
EXCLUDED = (18.0, 28.0)  # the P1S's excluded front-left corner, mm (bed_exclude_area)
# The toolhead can't reach that corner with its front cover on: a grid that went there
# knocked the cover off (HMS 0300_1200_0002_0001). The stock G-code's front-left extremes
# bound it: the end G-code pushes the cutter at X 20, Y -3, and the load line starts at
# X 18, Y 1. No move ends in, or passes through, X below 20 with Y below 30 (the
# excluded corner's 28, plus 2 mm).
KEEP_OUT = (20.0, EXCLUDED[1] + 2.0)
CENTER = (127.0, 127.0)  # a grid point; from outside KEEP_OUT, a straight move here is clear
AREA = 256.0  # the printable area's side, mm
BED_LOW = 250.0  # Z with the bed at its lowest, mm
Z_FEED, XY_FEED = 600, 6000  # mm per minute (Z as fast as the end G-code moves it)
IDLE = ("finish", "idle", "failed")
# Frames are compared by the 99th percentile of their gray-level difference at 320 x 180:
# about 4 between two frames of a still scene, 20 to 90 after a 2 mm bed step or a
# quarter-inch toolhead step.
AGREE = 8.0
CHANGE = 12.0
SHOWN = 8  # commands printed in full before the rest are only counted
MAX_FEED = 30000  # mm per minute: 500 mm/s, the P1S's top travel speed
CURRENT_PRINT = "M17 X1.2 Y1.2 Z0.75"  # the start G-code's motor current for printing
CURRENT_IDLE = "M17 X0.8 Y0.8 Z0.5"  # what the end G-code leaves
SPEEDS = (100, 250, 500)  # mm/s, for the blur sweeps
ACCEL = 10000  # mm/s^2, the start G-code's


def posts(margin=2.0):
    """Post centers, leaving out any post within margin of the excluded corner."""
    r = POST_D / 2 + margin
    return [(x, y) for y in GRID for x in GRID
            if not (x - r < EXCLUDED[0] and y - r < EXCLUDED[1])]


def blocked(x, y):
    """Whether the toolhead may not go to (x, y): the front-left corner, KEEP_OUT."""
    return x < KEEP_OUT[0] and y < KEEP_OUT[1]


def clear(a, b):
    """Whether a straight move from a to b stays out of the front-left corner."""
    n = int(np.hypot(b[0] - a[0], b[1] - a[1]) / 0.5) + 2
    return not any(blocked(a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
                   for t in np.linspace(0, 1, n))


def write_markers(path, n=48):
    """The posts as one binary STL, placed so the G-code puts them at posts()."""
    a = np.linspace(0, 2 * np.pi, n, endpoint=False)
    tris = []
    for cx, cy in posts():
        cy -= SLICER_Y
        ring = np.c_[cx + POST_D / 2 * np.cos(a), cy + POST_D / 2 * np.sin(a)]
        for i in range(n):
            (x0, y0), (x1, y1) = ring[i], ring[(i + 1) % n]
            h = POST_H
            tris += [((x0, y0, 0), (x1, y1, 0), (x1, y1, h)),
                     ((x0, y0, 0), (x1, y1, h), (x0, y0, h)),
                     ((cx, cy, h), (x0, y0, h), (x1, y1, h)),
                     ((cx, cy, 0), (x1, y1, 0), (x0, y0, 0))]
    v = np.array(tris, dtype=np.float32)
    normal = np.cross(v[:, 1] - v[:, 0], v[:, 2] - v[:, 0])
    normal /= np.linalg.norm(normal, axis=1, keepdims=True)
    rec = np.zeros(len(v), dtype=[("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])
    rec["n"], rec["v"] = normal, v
    with open(path, "wb") as f:
        f.write(b"print-watch calibration markers".ljust(80))
        f.write(struct.pack("<I", len(v)))
        f.write(rec.tobytes())
    return len(posts())


def gray(jpeg):
    im = Image.open(io.BytesIO(jpeg)).convert("L").resize((320, 180))
    return np.asarray(im, dtype=float)


def differ(a, b):
    return float(np.percentile(np.abs(a - b), 99))


class Printer:
    """Sends G-code through Home Assistant (or, without go, only prints it), refusing
    any move outside the phase's limits."""

    def __init__(self, go, min_z, allow_xy):
        self.go, self.min_z, self.allow_xy = go, min_z, allow_xy
        self.device, self.frame_hash, self.sent, self.z = None, None, 0, None
        self.xy = None  # the toolhead's last commanded position
        self.ref = None  # the last still kept, in gray

    def start(self):
        if not self.go:
            return
        status = pw.state("sensor", "print_status")
        if status not in IDLE:
            sys.exit(f"the printer isn't idle (print status {status}); nothing sent")
        tpl = "{{ device_id('sensor.%s_print_status') }}" % pw.PRINTER
        reply = pw.ha("/api/template", dict(template=tpl), raw=True)
        self.device = reply.decode().strip()
        if not self.device:
            sys.exit("can't find the printer's device in Home Assistant")
        pw.ha("/api/services/light/turn_on",
              dict(entity_id=f"light.{pw.PRINTER}_chamber_light"))
        # The scene as it is, so the first move has to show before a still is kept.
        time.sleep(2)
        self.fresh()
        self.ref = gray(self.fresh())

    def check(self, line):
        if line.split()[0] not in ("G0", "G1"):
            return
        words = dict((w[0], float(w[1:])) for w in line.split()[1:]
                     if re.fullmatch(r"[XYZF]-?[0-9.]+", w))
        if words.get("F", 0) > MAX_FEED:
            sys.exit(f"refusing {line!r}: faster than {MAX_FEED} mm per minute")
        if "Z" in words:
            if not self.min_z <= words["Z"] <= BED_LOW:
                sys.exit(f"refusing {line!r}: Z outside {self.min_z} to {BED_LOW}")
            self.z = words["Z"]
        if "X" in words or "Y" in words:
            if not self.allow_xy:
                sys.exit(f"refusing {line!r}: this phase moves only the bed")
            if self.z is None:
                sys.exit(f"refusing {line!r}: the bed's height isn't set yet")
            if not all(0 <= words.get(k, 0) <= AREA for k in "XY"):
                sys.exit(f"refusing {line!r}: outside the printable area")
            # Where the toolhead starts is unknown (outside the corner, presumably), and
            # only a move to the center is sure to stay clear of the corner from there.
            if self.xy is None and (words.get("X"), words.get("Y")) != CENTER:
                sys.exit(f"refusing {line!r}: the first move must go to {CENTER}")
            x0, y0 = self.xy or CENTER
            x1, y1 = words.get("X", x0), words.get("Y", y0)
            if not clear((x0, y0), (x1, y1)):
                sys.exit(f"refusing {line!r}: it reaches the front-left corner")
            self.xy = (x1, y1)

    def send(self, line):
        self.check(line)
        self.sent += 1
        if self.sent <= SHOWN:
            print("  " + line)
        if self.go:
            pw.ha("/api/services/bambu_lab/send_command",
                  dict(device_id=self.device, command=line))

    def fresh(self, timeout=10, stop=None):
        """The camera's next new frame (None if stop is set first)."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            if stop is not None and stop.is_set():
                return None
            try:
                jpeg = pw.ha(f"/api/camera_proxy/camera.{pw.PRINTER}_camera", raw=True)
            except OSError:
                jpeg = None
            if jpeg:
                h = hashlib.md5(jpeg).hexdigest()
                if h != self.frame_hash:
                    self.frame_hash = h
                    return jpeg
            time.sleep(0.15)
        sys.exit(f"no new frame from the camera in {timeout} s")

    def still(self, seconds):
        """After a move expected to take about seconds: the first frame that shows the
        move, then the second of two fresh frames that agree. Returns the still, how
        much those two frames differed, and whether the move showed at all."""
        if not self.go:
            return None, 0.0, True
        deadline = time.time() + seconds + 12
        a = gray(self.fresh())
        moved = self.ref is None
        while not moved and time.time() < deadline:
            moved = differ(a, self.ref) > CHANGE
            if not moved:
                a = gray(self.fresh())
        deadline = time.time() + seconds + 20
        while time.time() < deadline:
            jpeg = self.fresh()
            b = gray(jpeg)
            diff = differ(a, b)
            if diff < AGREE:
                self.ref = b
                return jpeg, diff, moved
            a = b
        sys.exit("the scene never stopped changing")


class Run:
    """Where a phase's stills and log go (nothing is written without go)."""

    def __init__(self, phase, go, folder=None):
        self.go = go
        stamp = f"{datetime.datetime.now():%Y%m%d-%H%M%S}"
        self.dir = Path(folder) if folder else OUT / f"{phase}-{stamp}"
        if go:
            self.dir.mkdir(parents=True, exist_ok=True)

    def save(self, jpeg, name, **info):
        if not self.go:
            return
        (self.dir / f"{name}.jpg").write_bytes(jpeg)
        info.update(file=f"{name}.jpg", time=f"{datetime.datetime.now():%H:%M:%S}")
        with open(self.dir / "log.jsonl", "a") as f:
            f.write(json.dumps(info) + "\n")


class Recorder(threading.Thread):
    """Saves every new frame until stopped, during a sweep."""

    def __init__(self, printer, run, label, **info):
        super().__init__(daemon=True)
        self.printer, self.out, self.label, self.info = printer, run, label, info
        self.halt = threading.Event()
        self.count = 0

    def run(self):
        while not self.halt.is_set():
            jpeg = self.printer.fresh(timeout=5, stop=self.halt)
            if jpeg is None:
                break
            self.count += 1
            self.out.save(jpeg, f"{self.label}-{self.count:03d}", sweep=self.label,
                          t=round(time.time(), 2), **self.info)

    def stop(self):
        self.halt.set()
        self.join()


def finish(p, minutes):
    if p.sent > SHOWN:
        print(f"  ... {p.sent - SHOWN} more")
    if not p.go:
        print(f"dry run: {p.sent} commands, about {minutes:.0f} minutes with --go")


def heights(args):
    zs = np.round(np.arange(args.min_z, args.max_z + 1e-9, args.step), 2)
    p = Printer(args.go, min_z=args.min_z, allow_xy=False)
    run = Run("heights", args.go)
    minutes = len(zs) * 5.0 / 60
    print(f"{len(zs)} bed heights, {zs[0]:g} to {zs[-1]:g} mm below the nozzle; "
          f"stills to {run.dir}")
    p.start()
    p.send("G90")
    last = BED_LOW
    for z in zs:
        p.send(f"G1 Z{z:.2f} F{Z_FEED}")
        jpeg, diff, moved = p.still(abs(z - last) / (Z_FEED / 60))
        run.save(jpeg, f"z{z:06.2f}", z=float(z), diff=round(diff, 1), moved=moved)
        last = z
    finish(p, minutes)


def grid_points(step):
    """The toolhead's grid, row by row, back and forth."""
    xs = np.round(np.arange(0.0, AREA + 1e-9, step), 2)
    pts = []
    for i, y in enumerate(xs):
        pts += [(x, y) for x in (xs if i % 2 == 0 else xs[::-1])]
    return pts


def toolhead(args):
    pts = grid_points(args.step)
    start = 0
    run = Run("toolhead", args.go, args.resume)
    if args.resume:
        done = [json.loads(line)["index"] for line in open(run.dir / "log.jsonl")]
        start = max(done) + 1 if done else 0
    p = Printer(args.go, min_z=BED_LOW - 10, allow_xy=True)
    todo = sum(1 for x, y in pts[start:] if not blocked(x, y))
    minutes = todo * 5.0 / 60
    print(f"{len(pts)} toolhead positions ({int(round(AREA / args.step)) + 1} per side, "
          f"{args.step:g} mm apart), less {sum(1 for x, y in pts if blocked(x, y))} in "
          f"the front-left corner; {todo} to go from number {start}; stills to {run.dir}")
    p.start()
    lower_bed(p, args.bed_low)
    last = CENTER
    for i in range(start, len(pts)):
        x, y = pts[i]
        if blocked(x, y):
            continue  # indexes stay those of the full grid, so --resume still works
        if not clear(last, (x, y)):
            # A row's turn beside the corner: go along Y first, then X.
            p.send(f"G1 X{last[0]:.2f} Y{y:.2f} F{XY_FEED}")
        p.send(f"G1 X{x:.2f} Y{y:.2f} F{XY_FEED}")
        dist = float(np.hypot(x - last[0], y - last[1]))
        jpeg, diff, moved = p.still(dist / (XY_FEED / 60))
        run.save(jpeg, f"x{x:06.2f}_y{y:06.2f}", index=i, x=float(x), y=float(y),
                 diff=round(diff, 1), moved=moved)
        last = (x, y)
    p.send(CURRENT_IDLE)
    finish(p, minutes)


def lower_bed(p, bed_low=False):
    """The bed to its lowest, the motors to printing current, the toolhead to the
    center (the one first move the corner guard allows). With bed_low, the bed is
    already at its lowest and is left alone: after a restart the printer doesn't know
    where Z is (home X and Y with G28 X first, as Bambu's start G-code does), so a Z
    move could drive the bed into the bottom of its travel."""
    p.send("G90")
    if bed_low:
        p.z = BED_LOW
    else:
        p.send(f"G1 Z{BED_LOW:.0f} F{Z_FEED}")
        p.still(BED_LOW / (Z_FEED / 60))
    p.send(CURRENT_PRINT)
    to_center(p)


def to_center(p):
    """From anywhere outside the corner, straight to the center: always clear of it."""
    p.send(f"G1 X{CENTER[0]:.2f} Y{CENTER[1]:.2f} F{XY_FEED}")
    p.still(AREA * 1.5 / (XY_FEED / 60))


def sweep_lines():
    """The blur sweeps' end points: along X, along Y, and both diagonals, each starting
    2 mm clear of the front-left corner where it would cross it."""
    lines = []
    for c in (10.0, 70.0, 130.0, 190.0, 250.0):
        x0 = KEEP_OUT[0] + 2 if c < KEEP_OUT[1] else 6.0
        y0 = KEEP_OUT[1] + 2 if c < KEEP_OUT[0] else 6.0
        lines.append((f"x-y{c:g}", (x0, c), (250.0, c)))
        lines.append((f"y-x{c:g}", (c, y0), (c, 250.0)))
    d0 = max(KEEP_OUT) + 2
    lines.append(("diag-up", (d0, d0), (250.0, 250.0)))
    lines.append(("diag-down", (6.0, 250.0), (250.0, 6.0)))
    return lines


def blur(args):
    p = Printer(args.go, min_z=BED_LOW - 10, allow_xy=True)
    run = Run("blur", args.go)
    lines = sweep_lines()
    plan = []
    for name, a, b in lines:
        length = float(np.hypot(b[0] - a[0], b[1] - a[1]))
        for v in SPEEDS:
            # One pass each way, as long as it takes to collect about --frames frames.
            one = length / v + v / ACCEL
            passes = max(2, int(np.ceil(args.frames / (2 * one))))
            plan.append((name, a, b, v, passes, 2 * passes * one))
    minutes = sum(t + 6 for *_, t in plan) / 60
    print(f"{len(plan)} sweeps ({len(lines)} lines x {len(SPEEDS)} speeds), about "
          f"{args.frames} frames each; stills to {run.dir}")
    p.start()
    lower_bed(p, args.bed_low)
    p.send(f"M204 S{ACCEL}")
    for name, a, b, v, passes, seconds in plan:
        to_center(p)  # between two sweeps' ends, a straight move could cut the corner
        p.send(f"G1 X{a[0]:.2f} Y{a[1]:.2f} F{XY_FEED}")
        p.still(AREA * 1.5 / (XY_FEED / 60))
        rec = Recorder(p, run, f"{name}-{v}", speed=v, start=a, end=b)
        if args.go:
            rec.start()
        for _ in range(passes):
            p.send(f"G1 X{b[0]:.2f} Y{b[1]:.2f} F{v * 60}")
            p.send(f"G1 X{a[0]:.2f} Y{a[1]:.2f} F{v * 60}")
        if args.go:
            time.sleep(seconds + 2)
            rec.stop()
            print(f"  {name} at {v} mm/s: {rec.count} frames")
    # Back to three grid points, slowly: do they still match the grid's stills?
    to_center(p)
    for x, y in ((63.5, 63.5), CENTER, (254.0, 254.0)):
        p.send(f"G1 X{x:.2f} Y{y:.2f} F{XY_FEED}")
        jpeg, diff, moved = p.still(AREA * 1.5 / (XY_FEED / 60))
        run.save(jpeg, f"check-x{x:06.2f}_y{y:06.2f}", x=x, y=y, diff=round(diff, 1))
    p.send(CURRENT_IDLE)
    finish(p, minutes)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", default=str(pw.CONFIG))
    sub = ap.add_subparsers(dest="phase", required=True)
    m = sub.add_parser("markers", help="write the marker model (STL)")
    m.add_argument("-o", "--out", default="markers.stl")
    h = sub.add_parser("heights", help="stills with the bed at many heights")
    h.add_argument("--min-z", type=float, default=8.0,
                   help="closest the bed comes to the nozzle, mm (default 8)")
    h.add_argument("--max-z", type=float, default=BED_LOW)
    h.add_argument("--step", type=float, default=2.0, help="mm between heights")
    t = sub.add_parser("toolhead", help="stills with the toolhead over a grid")
    t.add_argument("--step", type=float, default=6.35,
                   help="mm between grid points (default a quarter inch)")
    t.add_argument("--resume", metavar="DIR", help="continue an interrupted grid")
    b = sub.add_parser("blur", help="fast sweeps, frames taken throughout (after the "
                       "toolhead grid)")
    b.add_argument("--frames", type=int, default=12,
                   help="about how many frames to collect per sweep (default 12)")
    for s in (h, t, b):
        s.add_argument("--go", action="store_true", help="send to the printer")
    for s in (t, b):
        s.add_argument("--bed-low", action="store_true",
                       help="the bed is already at its lowest: don't move it (after a "
                       "restart, with only X and Y homed)")
    args = ap.parse_args()
    if args.phase == "markers":
        n = write_markers(args.out)
        print(f"wrote {args.out}: {n} posts")
        return
    pw.load_config(args.config)
    dict(heights=heights, toolhead=toolhead, blur=blur)[args.phase](args)


if __name__ == "__main__":
    main()
