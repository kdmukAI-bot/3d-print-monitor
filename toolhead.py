#!/usr/bin/env python3
"""Find the toolhead in a camera still, and what it hides, from a library of stills taken
with the toolhead at known places (calibrate.py's toolhead grid).

    toolhead.py build GRID_DIR --camera camera.json      # make the library
    toolhead.py locate still.jpg [--save marked.png]     # where the toolhead is
    toolhead.py blur BLUR_DIR                            # the blur test

The library keeps, for each grid point, a quarter-size gray copy of the still and the
pixels the toolhead and gantry cover there. The covered pixels are where the still
differs from a background without the toolhead: the median, pixel by pixel, of all the
grid's stills (the toolhead covers any one pixel in only a few of them). The toolhead's
dark lower body barely differs from the dark wall behind it, so the camera's model adds
it: its measured shape, projected. Where the bed and the print can show, the mask is that
shape alone. The rods and the rest of the toolhead are higher than the camera, so they
can't hide anything there, and what else changed between the stills is the toolhead's
shadow and reflections.

A still is placed by comparing it with every library still, but only over the part of
the frame the bed and the print can never show: pixels whose rays miss the box the bed
moves in (from the camera's model). That leaves the toolhead's upper body, the gantry,
and the chamber's walls, so the bed's height and whatever is printing don't matter, and
the comparison (a normalized correlation) ignores the camera's changing exposure. The
best match is the grid point nearest the toolhead, give or take one step along the
camera's line of sight, where the toolhead's picture barely changes. Where its picture
barely changes, neither do the pixels it hides, so such a miss costs the mask little.

A frame records the toolhead's motion over about 150 ms, so a moving toolhead is
smeared along its path, and a mask must cover the whole smear. The best match lands near
the smear's middle, so the masks of every grid still within REACH of it cover the smear
at the speeds the printer uses, without knowing which way the toolhead was moving. Some
of those places are nearer the camera than the toolhead was, and their masks would hide
the top of the part being printed, so given the layer's toolpath, the reach is limited
to where the toolhead can be while printing it: over the layer's outline.

PathMask does better with the nozzle's path in time (moves.py). It keeps only the
stretches of the path, as long as an exposure, that pass near the best match and whose
library stills, averaged, look like the frame. On a plate of eight parts, that and the
measured shape leave seven parts in the open in an average frame, instead of three.

The blur test checks this on every frame of calibrate.py's blur sweeps. It reports how
far from the sweep's line each frame is placed, and measures the smear: the stretch of
the line whose library stills, averaged, best match the frame (the toolhead spends as
long at each point of a move, so a smeared frame is that average). The masks along that
stretch show what the smear covers, and the test reports how much of it the masks
within REACH of the best match cover.
"""
import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage as ndi
from scipy.spatial import ConvexHull, QhullError, cKDTree

import moves
from camera import Camera

LIBRARY = Path.home() / ".local" / "share" / "3d-print-monitor" / "toolhead-library.npz"
SIZE = (320, 180)  # the library's copies of the stills, a quarter of the frame across
# The box the bed (and anything printed on it) can occupy, in printer coordinates: the
# printable area with room for the plate and the bed's frame around it, from the
# nozzle's plane down to the bed's lowest.
BED_BOX = ((-30.0, 286.0), (-30.0, 300.0), (-280.0, 0.0))
VARIES = 8.0  # gray levels: a pixel is used to place the toolhead if it varies this much
STILL = 4.0  # gray levels: a pixel this steady over the grid sets the exposure
DIFFERS = 18.0  # gray levels from the background: covered by the toolhead or gantry


def level(x0, x1, y0, y1, z):
    """A level rectangle of points."""
    return [(x, y, z) for x in np.linspace(x0, x1, 5) for y in np.linspace(y0, y1, 5)]


def ring(r, z):
    a = np.linspace(0, 2 * np.pi, 13)[:-1]
    return [(x, y, z) for x, y in zip(r * np.cos(a), r * np.sin(a))]


# The P1S toolhead's lower body as convex pieces, in mm from the nozzle's tip, about 1 mm
# larger than measured on the grid's stills.
BODY = tuple(np.array(p) for p in (
    level(-23, 30, -28, 30, 14) + level(-23, 30, -28, 30, 30),
    level(-23, 30, -28, 13, 14) + level(-23, 30, -28, 13, 11)
    + level(-17, 30, -28, 13, 4),  # the beveled underside
    ring(8, 4.5) + ring(2, 0)))  # the nozzle and its sock
# mm: the masks of grid stills this close to the best match cover the toolhead's smear
# at up to 500 mm/s (the blur test: at least 99% of it, in every frame).
REACH = 50.0
MID = 20.0  # mm from a sweep's ends: past this, the toolhead is at full speed
EXPOSURE = 0.17  # s of motion in a frame: the measured 0.15, with a little to spare
NEAR = 13.0  # mm from the best match to the middle of a stretch of path: two grid steps
CLOSE = 0.01  # a stretch counts if its score is this close to the best one's


def gray_small(image):
    """A still (path, PIL image, or an array already at library size) as a quarter-size
    gray array."""
    if isinstance(image, np.ndarray):
        return image.astype(np.float32)
    im = Image.open(image) if isinstance(image, (str, Path)) else image
    return np.asarray(im.convert("L").resize(SIZE, Image.BOX), dtype=np.float32)


def bed_zone(cam):
    """Pixels, at library size, whose rays pass through BED_BOX."""
    w, h = SIZE
    vv, uu = np.mgrid[0:h, 0:w]
    d = cam.rays((uu + 0.5) * cam.width / w, (vv + 0.5) * cam.height / h)
    o = np.array([cam.x, cam.y, cam.z])
    near = np.zeros((h, w))
    far = np.full((h, w), np.inf)
    for k, (lo, hi) in enumerate(BED_BOX):
        dk = np.where(np.abs(d[..., k]) < 1e-12, 1e-12, d[..., k])
        t1, t2 = (lo - o[k]) / dk, (hi - o[k]) / dk
        near = np.maximum(near, np.minimum(t1, t2))
        far = np.minimum(far, np.maximum(t1, t2))
    return near <= far


def body(cam, x, y):
    """Pixels, at library size, that the toolhead's lower body covers with the nozzle at
    X x, Y y."""
    return silhouette(cam, BODY, [(x, y)], SIZE)


def silhouette(cam, pieces, places, size):
    """Pixels, in a picture of the given size, that convex pieces of the toolhead cover
    with the nozzle at any of the places (X, Y)."""
    im = Image.new("1", size)
    d = ImageDraw.Draw(im)
    for x, y in places:
        for p in pieces:
            u, v, depth = cam.project(p + np.array([x, y, 0.0]))
            seen = depth > 1
            if seen.sum() >= 3:
                uv = np.c_[u[seen] * size[0] / cam.width, v[seen] * size[1] / cam.height]
                d.polygon([tuple(q) for q in uv[ConvexHull(uv).vertices]], fill=1)
    return np.asarray(im, bool)


def unit(v):
    """Rows less their mean, scaled to length one, for a normalized correlation."""
    v = v - v.mean(-1, keepdims=True)
    return v / (np.linalg.norm(v, axis=-1, keepdims=True) + 1e-9)


class Library:
    def __init__(self, pos, zone, upper, zone_px, background, steady, masks, source=""):
        self.pos = pos  # (N, 2) grid points, mm
        self.zone = zone  # pixels used to place the toolhead
        self.upper = upper  # pixels the bed can never show
        self.zone_px = zone_px  # (N, zone pixels) uint8
        self.background = background  # the scene without the toolhead
        self.steady = steady  # pixels that never change, for matching exposure
        self.masks = masks  # (N, h, w) bool: covered by the toolhead or gantry
        self.source = source
        self._unit = unit(zone_px.astype(np.float32))
        self.step = float(np.diff(np.unique(pos[:, 0])).min())  # the grid's spacing, mm

    @classmethod
    def build(cls, folder, cam, verbose=True):
        folder = Path(folder)
        rows = [json.loads(line) for line in open(folder / "log.jsonl")]
        # Every still counts, even one logged as not moved: a move that changed too little
        # of the frame to register (the toolhead out of view) still waited long enough.
        imgs = np.stack([gray_small(folder / r["file"]).astype(np.uint8) for r in rows])
        pos = np.array([(r["x"], r["y"]) for r in rows])
        f = imgs.astype(np.float32)
        spread = f.std(0)
        background = np.median(imgs, axis=0).astype(np.float32)
        upper = ~bed_zone(cam)
        zone = upper & (spread > VARIES)
        steady = spread < STILL
        lib = cls(pos, zone, upper, imgs[:, zone], background, steady, None, str(folder))
        bodies = np.stack([body(cam, *p) for p in pos])
        lib.masks = np.stack([lib.covered(a) for a in f]) & upper | bodies
        if verbose:
            print(f"{len(pos)} grid stills; {zone.sum()} pixels place the toolhead; "
                  f"it covers {100 * lib.masks.mean():.0f}% of the frame on average",
                  file=sys.stderr)
        return lib

    def covered(self, a):
        """Pixels where a quarter-size gray still differs from the background, after
        matching its exposure, kept only where joined to the part of the frame the bed
        never shows (the toolhead and gantry always reach there; reflections on the
        chamber's walls and exposure changes elsewhere don't)."""
        m = self.steady
        k, c = np.linalg.lstsq(np.c_[a[m], np.ones(m.sum())], self.background[m],
                               rcond=None)[0]
        d = np.abs(ndi.gaussian_filter(k * a + c, 1)
                   - ndi.gaussian_filter(self.background, 1))
        m = ndi.binary_closing(ndi.binary_opening(d > DIFFERS), iterations=2)
        m = ndi.binary_fill_holes(m)
        lab, n = ndi.label(m)
        keep = np.zeros(n + 1, bool)
        keep[np.unique(lab[self.upper & m])] = True
        keep[0] = False
        return keep[lab]

    def save(self, path):
        h, w = self.background.shape
        masks = np.packbits(self.masks.reshape(len(self.pos), -1), axis=1)
        np.savez_compressed(path, pos=self.pos, zone=self.zone, upper=self.upper,
                            zone_px=self.zone_px, background=self.background,
                            steady=self.steady, masks=masks, shape=np.array([h, w]),
                            source=np.array(self.source))

    @classmethod
    def load(cls, path=LIBRARY):
        z = np.load(path)
        h, w = z["shape"]
        masks = np.unpackbits(z["masks"], axis=1)[:, :h * w]
        masks = masks.reshape(-1, h, w).astype(bool)
        return cls(z["pos"], z["zone"], z["upper"], z["zone_px"], z["background"],
                   z["steady"], masks, str(z["source"]))

    def scores(self, image):
        return self._unit @ unit(gray_small(image)[self.zone])

    def locate(self, image):
        """(index of the nearest grid still, its X and Y, the match's score)."""
        sc = self.scores(image)
        i = int(np.argmax(sc))
        return i, self.pos[i], float(sc[i])

    def over(self, xy, margin=None):
        """Grid points the toolhead can be at while printing the points xy (N, 2), such as
        a layer's segment ends: inside their outline (convex hull), or within margin mm of
        it (by default, one grid step). Straight travels between them stay inside."""
        xy = np.asarray(xy, float)
        margin = self.step if margin is None else margin
        try:
            eq = ConvexHull(xy).equations  # unit outward normals; inside is negative
            return (eq[:, :2] @ self.pos.T + eq[:, 2:]).max(0) <= margin
        except (QhullError, ValueError):  # fewer than three points, or all on one line
            c = xy.mean(0)
            u = np.linalg.svd(xy - c)[2][0]  # the line's direction
            t = (xy - c) @ u
            if t.max() - t.min() < 1e-9:
                return np.hypot(*(self.pos - c).T) <= margin
            a, b = c + t.min() * u, c + t.max() * u
            return segment_distance(self.pos, a, b)[0] <= margin

    def mask(self, i, reach=REACH, frame=None, allowed=None):
        """Pixels the toolhead and gantry may cover with the toolhead at grid still i, or
        anywhere within reach mm of it (by default, enough to cover its smear); at library
        size, or the frame's (width, height). allowed (from over) limits the reach to
        where the G-code puts the toolhead; if the match itself lies outside it, the
        toolhead is elsewhere (purging, parked, or between layers), and the whole reach
        counts."""
        near = np.hypot(*(self.pos - self.pos[i]).T) <= reach + 1e-6
        if allowed is not None and allowed[i]:
            near &= allowed
        m = self.masks[near].any(0)
        if frame:
            m = np.asarray(Image.fromarray(m).resize(frame, Image.NEAREST))
        return m

    def line_stills(self, a, b):
        """The grid stills along the line from a to b, in order, and how far along the
        line each one is (mm)."""
        a, b = np.asarray(a, float), np.asarray(b, float)
        pts = a + np.linspace(0, 1, int(math.dist(a, b) / 2) + 1)[:, None] * (b - a)
        gap = np.hypot(*(self.pos[None] - pts[:, None]).transpose(2, 0, 1))
        idx = np.unique(np.argmin(gap, axis=1))
        d, s = segment_distance(self.pos[idx], a, b)
        idx, s = idx[d < self.step], s[d < self.step]
        order = np.argsort(s)
        return idx[order], s[order]

    def fit_stretch(self, image, idx, longest=30):
        """The run of stills idx (in order along a line) whose average best matches a
        still: (first, last, score), the score a normalized correlation as in scores.
        Uses sums of the stills' products, so each run costs only a few additions."""
        z = self.zone_px[idx].astype(np.float32)
        z -= z.mean(1, keepdims=True)  # the average of centered stills is centered
        f = unit(gray_small(image)[self.zone])
        p = np.concatenate([[0.0], np.cumsum(z @ f)])
        g = np.zeros((len(idx) + 1,) * 2)
        g[1:, 1:] = (z @ z.T).cumsum(0).cumsum(1)
        best = (-2.0, 0, 0)
        for i in range(len(idx)):
            for j in range(i, min(len(idx), i + longest)):
                norm2 = g[j + 1, j + 1] - g[i, j + 1] - g[j + 1, i] + g[i, i]
                c = (p[j + 1] - p[i]) / math.sqrt(norm2 + 1e-9)
                if c > best[0]:
                    best = (c, i, j)
        return best[1], best[2], float(best[0])


class PathMask:
    """Masks of the toolhead, limited to the moves the G-code makes near where it was
    found."""

    def __init__(self, lib, path=None):
        self.lib, self.path = lib, path  # path: a moves.Moves
        self.tree = cKDTree(lib.pos)
        self.px = lib.zone_px.astype(np.float32)
        self.px -= self.px.mean(1, keepdims=True)
        self._layer = None, None

    def stretches(self, xy, changing=None):
        """(the middle of every stretch of EXPOSURE seconds along a path sampled every
        moves.DT, the library's stills along each, and whether each is part of a filament
        change). changing: whether each sample is (by default, none is)."""
        n = round(EXPOSURE / moves.DT)
        pad = lambda a: np.r_[np.repeat(a[:1], n // 2, 0), a, np.repeat(a[-1:], n // 2, 0)]
        if changing is None:
            changing = np.zeros(len(xy), bool)
        xy, changing = pad(xy), pad(changing)
        view = np.lib.stride_tricks.sliding_window_view
        return (view(xy, n, axis=0).mean(-1)[::2], view(self.tree.query(xy)[1], n)[::2],
                view(changing, n).any(-1)[::2])

    def of_layer(self, layer, skip=()):
        """The stretches of a layer and of the ones either side of it, since the layer
        that the printer reports can be a couple of seconds behind. None without any
        moves."""
        key = layer, frozenset(skip)
        if self._layer[0] != key:
            m = np.concatenate([self.path.layer(k, skip)
                                for k in (layer - 1, layer, layer + 1)])
            stretches = None
            if len(m) > 1:
                xy, reached = moves.in_time(m)
                # Each sample belongs to the move that ends at the next point.
                end = np.searchsorted(reached, np.arange(len(xy)) * moves.DT)
                stretches = self.stretches(xy, m[np.clip(end, 0, len(m) - 1), 8] > 0)
            self._layer = key, stretches
        return self._layer[1]

    def mask(self, image, stretches, frame=None):
        """Pixels the toolhead may cover in a still, blur included, or None if the path
        passes nowhere near it outside a filament change (so the toolhead is away, at the
        cutter or the purge chute, or out of sight); at library size, or the frame's
        (width, height)."""
        i, pos, _ = self.lib.locate(image)
        if stretches is None:
            return None
        middle, idx, changing = stretches
        near = (np.hypot(*(middle - pos).T) <= NEAR) & ~changing
        if not near.any():
            return None
        idx = np.unique(np.sort(idx[near], axis=1), axis=0)
        f, score = unit(gray_small(image)[self.lib.zone]), np.empty(len(idx))
        for s in range(0, len(idx), 200):
            avg = self.px[idx[s:s + 200]].mean(1)
            score[s:s + 200] = avg @ f / (np.linalg.norm(avg, axis=1) + 1e-9)
        keep = idx[score >= score.max() - CLOSE]
        m = self.lib.masks[np.unique(np.r_[i, keep.ravel()])].any(0)
        if frame:
            m = np.asarray(Image.fromarray(m).resize(frame, Image.NEAREST))
        return m


def segment_distance(p, a, b):
    """Distance from points p (N, 2) to the segment a-b, and how far along it (mm)."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    t = np.clip(((p - a) @ (b - a)) / ((b - a) @ (b - a)), 0, 1)
    foot = a + t[:, None] * (b - a)
    return np.hypot(*(p - foot).T), t * math.dist(a, b)


def blur_test(lib, folder, reach=REACH):
    """Each sweep frame's speed, sweep (x, y, or d for a diagonal), distance from the
    line where placed (mm), the best still's score, the smear (mm), whether the frame
    is mid-move, and the share of the smear's pixels covered by the best still's mask,
    by the masks within reach of it, and by PathMask's (NaN where it gives none)."""
    folder, path = Path(folder), PathMask(lib)
    rows = [json.loads(line) for line in open(folder / "log.jsonl")]
    out = []
    for r in rows:
        if "sweep" not in r:
            i, p, s = lib.locate(folder / r["file"])
            print(f"check still at X {r['x']:g}, Y {r['y']:g}: placed at X {p[0]:g}, "
                  f"Y {p[1]:g}, score {s:.3f}")
            continue
        a, b = r["start"], r["end"]
        img = gray_small(folder / r["file"])
        i, p, score = lib.locate(img)
        off = float(segment_distance(p[None], a, b)[0][0])
        idx, s = lib.line_stills(a, b)
        first, last, _ = lib.fit_stretch(img, idx)
        # Each still stands for one grid step of the line, so the run spans one more.
        length = s[last] - s[first] + lib.step
        mid = min(s[first], math.dist(a, b) - s[last]) >= MID
        smeared = lib.masks[idx[first:last + 1]].any(0)
        n = smeared.sum()
        alone = (lib.masks[i] & smeared).sum() / n
        near = (lib.mask(i, reach) & smeared).sum() / n
        back_and_forth = np.array([(*p, r["speed"], 10000, 0) for p in (a, b, a)], float)
        m = path.mask(folder / r["file"], path.stretches(moves.in_time(back_and_forth)[0]))
        along = np.nan if m is None else (m & smeared).sum() / n
        out.append((r["speed"], r["sweep"][0], off, score, length, mid, alone, near, along))
    return out


def report_blur(out, reach=REACH):
    speeds = sorted(set(o[0] for o in out))
    top = [o[4] / o[0] for o in out if o[0] == speeds[-1] and o[5]]
    worst = min(o[7] for o in out)
    print(f"A frame spans about {1000 * np.median(top):.0f} ms of the toolhead's motion "
          f"(at {speeds[-1]} mm/s). Masks within {reach:g} mm of the best match cover at "
          f"least {100 * worst:.1f}% of the smear in every frame. Masks limited to the "
          f"path cover at least {100 * np.nanmin([o[8] for o in out]):.1f}%, and "
          f"{100 * np.nanpercentile([o[8] for o in out], 5):.1f}% in 19 of 20 frames "
          f"({sum(np.isnan(o[8]) for o in out)} frames without one).")
    print()
    print("            placed off the line     smear, mid-move     the best still's mask")
    print("   speed    median   within 10 mm   median   frames     "
          "covers (median, worst)")
    for v in speeds:
        sel = [o for o in out if o[0] == v]
        off = np.array([o[2] for o in sel])
        sm = np.array([o[4] for o in sel if o[5]])
        alone = np.array([o[6] for o in sel])
        within = 100 * np.mean(off <= 10)
        print(f"{v:4d} mm/s  {np.median(off):4.1f} mm   {within:5.0f}%     "
              f"{np.median(sm):4.0f} mm   {len(sm):3d} of {len(sel):3d}  "
              f"{100 * np.median(alone):3.0f}%, {100 * alone.min():3.0f}%")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="make the library from a toolhead grid run")
    b.add_argument("grid", help="the toolhead grid's folder (calibrate.py toolhead)")
    b.add_argument("--camera", default=str(Path.home() / ".config" / "3d-print-monitor" /
                                           "camera.json"))
    b.add_argument("-o", "--out", default=str(LIBRARY))
    loc = sub.add_parser("locate", help="where the toolhead is in stills")
    loc.add_argument("still", nargs="+")
    loc.add_argument("--save", help="mark what the toolhead covers (one still only)")
    loc.add_argument("--reach", type=float, default=REACH,
                     help=f"mm around the match to mask (default {REACH:g}: covers the "
                     "smear of a moving toolhead; 0 for one at rest)")
    t = sub.add_parser("blur", help="the blur test, on a blur sweeps run")
    t.add_argument("folder", help="the blur run's folder (calibrate.py blur)")
    for s in (loc, t):
        s.add_argument("--library", default=str(LIBRARY))
    args = ap.parse_args()

    if args.cmd == "build":
        lib = Library.build(args.grid, Camera.load(args.camera))
        lib.save(args.out)
        print(f"wrote {args.out}")
        return
    lib = Library.load(args.library)
    if args.cmd == "locate":
        for path in args.still:
            i, p, s = lib.locate(path)
            print(f"X {p[0]:6.2f}  Y {p[1]:6.2f}  score {s:.3f}  {path}")
        if args.save:
            rgb = np.asarray(Image.open(args.still[0]).convert("RGB"), dtype=np.float32)
            m = lib.mask(i, args.reach, frame=(rgb.shape[1], rgb.shape[0]))
            rgb[m] = 0.5 * rgb[m] + 0.5 * np.array([255, 0, 255])
            Image.fromarray(rgb.astype(np.uint8)).save(args.save)
    elif args.cmd == "blur":
        report_blur(blur_test(lib, args.folder))


if __name__ == "__main__":
    main()
