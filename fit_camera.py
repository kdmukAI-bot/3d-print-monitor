#!/usr/bin/env python3
"""Fit the printer camera's model from stills of a print in progress, using the print
itself as the calibration target.

The G-code says exactly where the plastic is, and on a printer whose bed drops one layer
height per layer, the same part passes through the frame at known heights below the
nozzle's plane. Each still contributes the part's outline (its white silhouette against
the plate), at the layer the printer reported when the still was taken:

    fit_camera.py JOB.gcode --still a.jpg:14 --still b.jpg:110 --still c.jpg:243 \\
        -o camera.json

The fit matches three things per still: every point of the seen outline should lie near
a point of the predicted part, every predicted point should fall inside the seen part,
and the start G-code's prime line (along the plate's front edge) should land on light
pixels. Only light plastic on a darker plate is segmented (a white or pale filament);
rows near the nozzle's plane, where the toolhead and its shadow cover the part, are left
out.

A round part looks the same from mirrored camera positions, so the part alone can't tell
a camera at the front left from one at the front right; the prime line, far off to one
side, can. Stills of a part that isn't round help too. Use stills spread over many
layers.

With G-code for a printer whose bed slides (the A1), the stills have to be from the
printer's own time-lapse, taken with the bed parked (parked.py, docs/a1.md). Where such a
printer's camera is fixed is fitted too: on the frame, or on the gantry.
"""
import argparse
import math
import sys

import numpy as np
from PIL import Image
from scipy import ndimage as ndi
from scipy.optimize import least_squares
from scipy.spatial import cKDTree

import parked
import toolpath
from camera import Camera

EDGE_TOP = 60  # px: side edges are used only this far below the part's top in the frame
SAMPLE = 1.0  # mm between predicted points along the walls
FREE = ("x", "y", "z", "yaw", "pitch", "roll", "f", "k1", "k2")  # the fitted parameters
LENS = 0.3  # the most distortion (k1, k2) allowed with a sliding bed
ROUGH = 100.0  # mm: how far off --near may be, each way

def white_mask(rgb):
    """The pale part in a still: bright, unsaturated pixels that lean blue (white
    filament under the chamber light), after a median filter that removes the textured
    plate's glints; glare on the gold plate leans red. Of the pieces found, keeps the
    largest near the frame's middle, leaving out any that touch the frame's top edge (the
    toolhead's body)."""
    a = ndi.median_filter(rgb.astype(np.float32), size=(5, 5, 1))
    lo, hi = a.min(2), a.max(2)
    m = (lo > 140) & ((hi - lo) < 0.25 * hi) & (a[..., 2] - a[..., 0] > -8)
    m = ndi.binary_opening(m, iterations=1)
    lab, n = ndi.label(m)
    if n == 0:
        return m
    h, w = m.shape
    yy, xx = np.nonzero(m)
    near = np.bincount(lab[yy, xx], weights=1.0 / (1 + np.hypot(xx - w / 2, yy - h / 2)),
                       minlength=n + 1)
    near[0] = 0
    near[np.unique(lab[0])] = 0
    if not near.any():  # every piece touches the top edge
        return np.zeros_like(m)
    return ndi.binary_fill_holes(lab == near.argmax())


class Still:
    """What one still shows: the seen outline points, and a distance map outside the
    seen part."""

    def __init__(self, path, layer, park=None, z_nozzle=0.0):
        """park, z_nozzle: with a sliding bed, where it was and the layer's height."""
        self.path, self.layer, self.park, self.z_nozzle = path, layer, park, z_nozzle
        rgb = np.asarray(Image.open(path).convert("RGB"))
        self.shape = rgb.shape[:2]
        self.mask = white_mask(rgb)
        ys, xs = np.nonzero(self.mask)
        if len(ys) < 200:
            raise ValueError(f"{path}: no light part found in the frame")
        self.part_top = ys.min()
        self.edge_top = self.part_top + EDGE_TOP
        pts = []
        # The bottom of the outline, column by column (the brim's or the first layer's
        # front edge), leaving out the ends where it turns up the sides.
        x_lo, x_hi = xs.min(), xs.max()
        trim = 0.04 * (x_hi - x_lo)
        for x in range(int(x_lo + trim), int(x_hi - trim) + 1, 2):
            col = np.nonzero(self.mask[:, x])[0]
            if len(col):
                pts.append((x + 0.5, col.max() + 0.5))
        # Both sides, row by row, below the toolhead's shadow.
        for y in range(int(self.edge_top), int(ys.max()) + 1, 2):
            row = np.nonzero(self.mask[y])[0]
            if len(row):
                pts.append((row.min() + 0.5, y + 0.5))
                pts.append((row.max() + 0.5, y + 0.5))
        self.outline = np.array(pts)
        # Distance to the part, for predicted points that land outside it (a pixel's
        # slack for the mask's own edge).
        self.outside = ndi.distance_transform_edt(~ndi.binary_dilation(self.mask))
        self.prime = find_prime(rgb, self.mask)


    def view(self, cam):
        """The camera as this still sees the print."""
        return cam.parked(self.park, self.z_nozzle) if self.park else cam


def find_prime(rgb, part):
    """Pixels of the start G-code's prime line: the longest thin light line on the plate,
    apart from the part, spanning at least 50 rows (the strips lying at the plate's back
    lie flat in the frame). A thin line gets a lighter filter than the part. Returns an
    (N, 2) array of (x, y), possibly empty."""
    a = ndi.median_filter(rgb.astype(np.float32), size=(3, 3, 1))
    lo, hi = a.min(2), a.max(2)
    light = (lo > 120) & ((hi - lo) < 0.3 * hi) & (a[..., 2] - a[..., 0] > -15)
    light &= ~ndi.binary_dilation(part, iterations=6)
    light[:200] = False  # above the nozzle's plane: never on the bed
    lab, _ = ndi.label(light, structure=np.ones((3, 3)))
    best, best_len = 0, 0.0
    for i, sl in enumerate(ndi.find_objects(lab), 1):
        h, w = sl[0].stop - sl[0].start, sl[1].stop - sl[1].start
        diag = math.hypot(h, w)
        if h >= 50 and diag > best_len and np.count_nonzero(lab[sl] == i) / diag < 10:
            best, best_len = i, diag
    if not best:
        return np.zeros((0, 2))
    ys, xs = np.nonzero(lab == best)
    return np.c_[xs + 0.5, ys + 0.5][::3]


def wall_points(tp, layer, step=SAMPLE):
    """3D points on the outside faces of the outer walls and the brim, printed by the end
    of the given layer, with Z measured from the nozzle's plane at that layer."""
    z_nozzle = tp.layer_z[layer]
    keep = (tp.layer >= 1) & (tp.layer <= layer) & tp.feature_mask("Outer wall", "Brim")
    # Thin out the layers so a tall part doesn't swamp the fit: about 150 layers at most.
    every = max(1, layer // 150)
    keep &= (tp.layer % every == 0) | (tp.layer <= 3) | tp.feature_mask("Brim")
    t = tp.select(keep)
    out = []
    for lay in np.unique(t.layer):
        m = t.layer == lay
        x0, y0, x1, y1 = t.x0[m], t.y0[m], t.x1[m], t.y1[m]
        cx = np.r_[x0, x1].mean()
        cy = np.r_[y0, y1].mean()
        seg = np.hypot(x1 - x0, y1 - y0)
        n = np.maximum(1, np.ceil(seg / step)).astype(int)
        idx = np.repeat(np.arange(len(seg)), n)
        frac = (np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n) + 0.5) / n[idx]
        px = x0[idx] + (x1 - x0)[idx] * frac
        py = y0[idx] + (y1 - y0)[idx] * frac
        # The outer face lies half a line width out from the path, away from the layer's
        # middle.
        nx, ny = -(y1 - y0)[idx], (x1 - x0)[idx]
        norm = np.hypot(nx, ny) + 1e-9
        nx, ny = nx / norm, ny / norm
        flip = np.where(nx * (px - cx) + ny * (py - cy) < 0, -1.0, 1.0)
        half = t.width[m][idx] / 2
        px, py = px + flip * nx * half, py + flip * ny * half
        pz = t.z[m][idx] - t.height[m][idx] / 2 - z_nozzle
        out.append(np.c_[px, py, pz])
    return np.vstack(out)


def prime_points(tp, layer, step=SAMPLE):
    """3D points along whatever the start G-code laid on the plate before the first layer
    (on Bambu Lab printers, the prime line along the plate's front edge), with Z measured
    from the nozzle's plane at the given layer. Far from the part and not symmetric, it
    pins the camera's direction and the lens's distortion."""
    t = tp.select(tp.layer == 0)
    step = min(step, 0.5)
    if len(t.x0) == 0:
        return np.zeros((0, 3))
    seg = np.hypot(t.x1 - t.x0, t.y1 - t.y0)
    n = np.maximum(1, np.ceil(seg / step)).astype(int)
    idx = np.repeat(np.arange(len(seg)), n)
    frac = (np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n) + 0.5) / n[idx]
    px = t.x0[idx] + (t.x1 - t.x0)[idx] * frac
    py = t.y0[idx] + (t.y1 - t.y0)[idx] * frac
    pz = t.z[idx] - t.height[idx] / 2 - tp.layer_z[layer]
    return np.c_[px, py, pz]


def residuals(vec, base, stills, points, weight_inside=0.5, weight_prime=1.0):
    cam = base_with(base, vec)
    res = []
    for s, (pts, prime) in zip(stills, points):
        view = s.view(cam)
        u, v, depth = view.project(pts)
        # Seen outline to the nearest predicted point.
        d, _ = cKDTree(np.c_[u, v][depth > 1]).query(s.outline)
        res.append(d)
        # Predicted points (below the shadowed rows) outside the seen part. Points
        # outside those rows count as zero, so the residual keeps its length.
        h, w = s.shape
        used = (depth > 1) & (v > s.edge_top)
        far = ndi.map_coordinates(s.outside, [np.clip(v, 0, h - 1), np.clip(u, 0, w - 1)],
                                  order=1, mode="nearest")
        # A point beyond the frame's edge is as far out as it is past the edge.
        far += np.hypot(np.clip(-u, 0, None) + np.clip(u - (w - 1), 0, None),
                        np.clip(v - (h - 1), 0, None))
        res.append(weight_inside * np.where(used, far, 0.0))
        # The seen prime line should lie on the predicted one, and the predicted line,
        # where it falls in the frame, near the seen one (capped: the line may be broken).
        if len(prime) and len(s.prime):
            u, v, depth = view.project(prime)
            ok = depth > 1
            d, _ = cKDTree(np.c_[u, v][ok]).query(s.prime)
            res.append(weight_prime * d)
            inside = ok & (u >= 0) & (u < w - 1) & (v >= 200) & (v < h - 1)
            back, _ = cKDTree(s.prime).query(np.c_[u, v])
            res.append(0.3 * weight_prime * np.where(inside, np.minimum(back, 40.0), 0.0))
    return np.concatenate(res)


def look_at(x, y, z, target, f, w, h):
    dx, dy, dz = target[0] - x, target[1] - y, target[2] - z
    yaw = math.degrees(math.atan2(dx, dy))
    pitch = math.degrees(math.atan2(-dz, math.hypot(dx, dy)))
    return Camera(x=x, y=y, z=z, yaw=yaw, pitch=pitch, roll=0.0, f=f, u0=w / 2,
                  v0=h / 2, width=w, height=h)


def grid_starts(stills, points, w, h, keep=3):
    """Starting cameras for a P1S: a grid of places along the chamber's left front wall,
    each aimed at the part with a focal length that gives the part its seen size; the
    few that already fit best."""
    pts = np.vstack([p for p, _ in points])
    target = np.median(pts, axis=0)
    seen = np.median([np.ptp(s.outline[:, 0]) for s in stills])
    size = np.ptp(pts[:, 0])
    tried = []
    for x in (-70, -45, -20, 5, 30, 55):
        for y in (-60, -35, -10, 15, 40):
            for z in (15, 25, 35):
                dist = math.dist((x, y, z), target)
                cam = look_at(x, y, z, target, seen / (size / dist), w, h)
                vec = np.array([getattr(cam, n) for n in FREE])
                cost = np.sum(np.minimum(residuals(vec, cam, stills, points), 50.0) ** 2)
                tried.append((cost, cam))
    tried.sort(key=lambda t: t[0])
    return [cam for _, cam in tried[:keep]]


def sliding_starts(stills, points, near, w, h):
    """Starting cameras for a printer whose bed slides, one for each of the two places the
    camera can be fixed to: from roughly where it is (see --near), moved to where the
    part's extent in every still comes out right. The part's outline alone won't do: from
    the plate's other side, it can look the same."""
    few = [p[::max(1, len(p) // 1500)] for p, _ in points]
    seen = np.array([[f(xy) for xy in s.outline.T for f in (np.min, np.max)] for s in stills])
    names = FREE[:7]  # not the lens's distortion

    def camera(vec, mount):
        return Camera(**dict(zip(names, map(float, vec))), u0=w / 2, v0=h / 2, width=w,
                      height=h, mount=mount)

    def extent(vec, mount):
        out = []
        for s, p, want in zip(stills, few, seen):
            u, v, depth = s.view(camera(vec, mount)).project(p)
            if (depth <= 1).any():
                return np.full(seen.size, 1e4)
            out.append(np.array([u.min(), u.max(), v.min(), v.max()]) - want)
        return np.concatenate(out)

    out, middle = [], len(stills) // 2
    target, size = np.median(few[middle], 0), np.ptp(few[middle][:, 0])
    most = np.r_[np.full(3, ROUGH), np.full(4, np.inf)]
    for mount in ("gantry", "frame"):
        at = stills[middle].view(Camera(*near, 0, 0, 0, 1, 0, 0, mount=mount))
        far = math.dist((at.x, at.y, at.z), target)
        aim = look_at(at.x, at.y, at.z, target, np.ptp(seen[middle][:2]) / size * far, w, h)
        vec = np.array([*near, aim.yaw, aim.pitch, 0.0, aim.f])
        sol = least_squares(extent, vec, args=(mount,), loss="soft_l1", f_scale=3.0,
                            x_scale="jac", bounds=(vec - most, vec + most))
        out.append(camera(sol.x, mount))
    return out


def base_with(base, vec):
    data = dict((n, getattr(base, n)) for n in Camera.NAMES)
    data.update(zip(FREE, map(float, vec)))
    return Camera(**data, width=base.width, height=base.height, mount=base.mount)


def fit(stills, points, start, verbose=True):
    x0 = np.array([getattr(start, n) for n in FREE])
    # From a rough start, a lens left free can fold part of the print out of the view,
    # where it costs nothing.
    most = [LENS if start.mount and n in ("k1", "k2") else np.inf for n in FREE]
    sol = least_squares(residuals, x0, args=(start, stills, points), loss="soft_l1",
                        f_scale=3.0, x_scale="jac", diff_step=1e-4, max_nfev=400,
                        bounds=(np.negative(most), most))
    cam = base_with(start, sol.x)
    return cam, sol


def report(cam, stills, points):
    """Per still: the median and 90th percentile distance, in pixels, from the seen
    outline to the predicted part, and the median distance from the predicted prime line
    (where it is in the frame) to the nearest light pixel."""
    rows = []
    for s, (pts, prime) in zip(stills, points):
        view = s.view(cam)
        u, v, depth = view.project(pts)
        d, _ = cKDTree(np.c_[u, v][depth > 1]).query(s.outline)
        line = float("nan")
        if len(prime) and len(s.prime):
            u, v, depth = view.project(prime)
            line = float(np.median(cKDTree(np.c_[u, v][depth > 1]).query(s.prime)[0]))
        rows.append((s.path, s.layer, np.median(d), np.percentile(d, 90), line))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("gcode", help="the job's G-code (.gcode or .gcode.3mf)")
    ap.add_argument("--still", action="append", required=True, metavar="JPEG:LAYER",
                    help="a still and the layer the printer reported when it was taken")
    ap.add_argument("--check", action="append", default=[], metavar="JPEG:LAYER",
                    help="a still to test the fit on, not used to fit it")
    ap.add_argument("--init", help="a camera JSON to start from (default: a P1S guess)")
    ap.add_argument("--near", type=float, nargs=3, metavar=("X", "Y", "Z"),
                    help="with a sliding bed: roughly where the camera is, in mm from the "
                         "nozzle, with the nozzle down on the plate at X 0 (X to the right, Y "
                         "to the back, Z up)")
    ap.add_argument("-o", "--out", default="camera.json")
    args = ap.parse_args()

    text = toolpath.read_text(args.gcode)
    tp, slides = toolpath.parse(text), parked.slides(text)
    try:
        parks = parked.parks(text) if slides else {}
    except ValueError as e:
        sys.exit(str(e))
    if slides and not (args.near or args.init):
        ap.error("this printer's bed slides, so --near is needed (docs/a1.md)")

    def load(items):
        stills, points = [], []
        for item in items:
            path, layer = item.rsplit(":", 1)
            layer = int(layer)
            if slides and layer not in parks:
                sys.exit(f"the G-code takes no time-lapse picture in layer {layer}")
            s = Still(path, layer, parks.get(layer), tp.layer_z[layer])
            stills.append(s)
            points.append((wall_points(tp, s.layer), prime_points(tp, s.layer)))
        return stills, points

    try:
        stills, points = load(args.still)
        checks, cpoints = load(args.check)
        h, w = stills[0].shape
        init = Camera.load(args.init, sliding=True) if args.init else None
        if init:
            init.check_bed(slides, args.init)
        size = init or Camera(0, 0, 0, 0, 0, 0, 1, 0, 0, width=w, height=h)
        for s in stills + checks:
            size.check_size(s.shape[::-1], s.path)
    except ValueError as e:
        sys.exit(str(e))
    if init:
        starts = [init]
    else:
        starts = (sliding_starts(stills, points, args.near, w, h) if slides
                  else grid_starts(stills, points, w, h))
    best = None
    for start in starts:
        cam, sol = fit(stills, points, start)
        on = f"on the {start.mount}, " if start.mount else ""
        print(f"start {on}yaw {start.yaw:+.0f}: cost {sol.cost:.3f}", file=sys.stderr)
        if best is None or sol.cost < best[1].cost:
            best = (cam, sol)
    cam = best[0]
    print("camera:", ", ".join(f"{n} {getattr(cam, n):.4g}" for n in Camera.NAMES)
          + (f", fixed to the {cam.mount}" if cam.mount else ""))
    print("fit (seen outline to predicted part, px; prime line to the nearest light "
          "pixel, px):")
    for path, layer, med, p90, line in report(cam, stills, points):
        print(f"  layer {layer:4d}: part median {med:.1f}, 90% {p90:.1f}; prime line "
              f"{line:.1f}  {path}")
    if args.check:
        print("check (stills not used in the fit):")
        for path, layer, med, p90, line in report(cam, checks, cpoints):
            print(f"  layer {layer:4d}: part median {med:.1f}, 90% {p90:.1f}; prime line "
                  f"{line:.1f}  {path}")
    cam.save(args.out, fitted_from=[f"{s.path}:{s.layer}" for s in stills])
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
