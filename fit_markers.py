#!/usr/bin/env python3
"""Fit the printer camera's model from the calibration run's marker stills: white posts
at known places on the plate, seen with the bed at many known heights.

    fit_markers.py markers.gcode.3mf POSTS_DIR --empty EMPTY_DIR \\
        --init cameras/p1s.json -o camera.json --show overlays/

POSTS_DIR is a heights run with the marker print on the plate, EMPTY_DIR the same heights
on the empty plate (see calibrate.py), and the G-code is the marker print's own: the
posts' places and height are read from it. Stills whose move never showed (the bed out
of view) are skipped.

Each post is found as a blob that differs from the empty plate at the same height: smooth
where the plate is speckled (which catches a near post's shaded side), or clearly
brighter than the plate. Dark blobs (the posts' shadows) and blobs cut by the frame's
edge are dropped. The blob's centroid is compared with the centroid of the post's
silhouette as the model draws it (the outline around its projected top and bottom).

The fit runs in two stages:

- Coarse: every predicted post is pulled toward the nearest blob and every blob toward
  the nearest predicted post, with the pull capped, over a sample of the stills, from
  many starting cameras around the given one with a plain fisheye lens. The grid is
  periodic, so a fit can lock onto a match shifted by a post or two (one did from a
  start 40 mm off). The best few cameras are therefore also tried moved by whole grid
  steps, and the grid's edges (and the empty front-left corner) pick the true match.
- Fine: each predicted post is matched to a blob of the right size, alone within a
  small radius, and the camera is fitted to those matches with a lens of four terms and
  a free center. The match and fit repeat until the matches stop changing.

Each match is weighted inversely to how many matches share its part of the frame, so the
frame's edges count as much as its middle. The lens is held to grow steadily out to well
past the frame's corners, so it can't fold back inside the frame. Posts listed with
--hold-out (by default a set around the grid's edge) are left out of the fit and
reported on their own, as a check of the fit near the frame's edges; the camera saved
is then refitted with every post.
"""
import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage as ndi
from scipy.optimize import least_squares
from scipy.spatial import ConvexHull, cKDTree

import toolpath
from camera import Camera

LENS = ("f", "u0", "v0", "k1", "k2", "k3", "k4")
POSE = ("x", "y", "z", "yaw", "pitch", "roll")
COARSE = POSE + ("f",)
FINE = POSE + LENS
CELL = 64  # px: the frame's cells for weighting matches
GUARD = 1.2  # rad: the lens must keep growing out to this angle off its axis
RING = 24  # points around each projected circle of a post


def posts_from_gcode(tp):
    """Each post's center (x, y) and top height, from the outer walls: walls are grouped
    by the post they surround, and a circle is fitted to each group."""
    walls = tp.select(tp.feature_mask("Outer wall") & (tp.layer >= 1))
    x = np.r_[walls.x0, walls.x1]
    y = np.r_[walls.y0, walls.y1]
    z = np.r_[walls.z, walls.z]
    # Group points closer than 6 mm (posts are 8 mm across, 24 mm apart).
    lab = np.full(len(x), -1)
    tree = cKDTree(np.c_[x, y])
    n = 0
    for i in range(len(x)):
        if lab[i] >= 0:
            continue
        todo = [i]
        lab[i] = n
        while todo:
            j = todo.pop()
            for k in tree.query_ball_point((x[j], y[j]), 6.0):
                if lab[k] < 0:
                    lab[k] = n
                    todo.append(k)
        n += 1
    out = []
    for i in range(n):
        m = lab == i
        a = np.c_[2 * x[m], 2 * y[m], np.ones(m.sum())]
        cx, cy, c = np.linalg.lstsq(a, x[m] ** 2 + y[m] ** 2, rcond=None)[0]
        r = math.sqrt(c + cx * cx + cy * cy) + float(walls.width.mean()) / 2
        out.append((cx, cy, float(z[m].max()), r))
    out.sort(key=lambda p: (round(p[1]), p[0]))
    return np.array(out)


def load_rgb(path):
    return np.asarray(Image.open(path).convert("RGB"), dtype=np.float32)


def local_sd(g, n=7):
    mu = ndi.uniform_filter(g, n)
    return np.sqrt(np.maximum(ndi.uniform_filter(g * g, n) - mu * mu, 0.0))


def find_blobs(rgb, empty, top=200):
    """Blobs where the still differs from the empty plate: (cx, cy, area) per blob, and
    the mask. Rows above top (never the plate) set the exposure: the camera's automatic
    exposure darkens the frame when the white posts fill it."""
    g, gb = rgb.mean(2), empty.mean(2)
    a = np.c_[gb[:top].ravel(), np.ones(gb[:top].size)]
    k, c = np.linalg.lstsq(a, g[:top].ravel(), rcond=None)[0]
    gb = k * gb + c
    sd, sd_empty = local_sd(g), local_sd(gb)
    gm = ndi.median_filter(g, 3)
    smooth_on_texture = (sd < 12) & (sd_empty > 16) & (gm > 60)
    brighter = (gm > ndi.uniform_filter(gb, 9) + 35) & (sd < 25)
    m = ndi.binary_opening(smooth_on_texture | brighter, iterations=2)
    m = ndi.binary_fill_holes(ndi.binary_closing(m, iterations=2))
    lab, n = ndi.label(m)
    if n == 0:
        return np.zeros((0, 3)), m
    idx = np.arange(1, n + 1)
    area = ndi.sum(m, lab, idx)
    bright = ndi.mean(gm, lab, idx)
    cy, cx = np.array(ndi.center_of_mass(m, lab, idx)).T
    edge = np.zeros(n + 1, bool)
    edge[np.unique(np.r_[lab[0], lab[-1], lab[:, 0], lab[:, -1]])] = True
    keep = (area >= 20) & (bright > 140) & ~edge[1:]
    return np.c_[cx + 0.5, cy + 0.5, area][keep], m


class Shot:
    """One still: the bed's height and the blobs found."""

    def __init__(self, path, z, empty_path):
        self.path, self.z = path, z
        rgb = load_rgb(path)
        self.shape = rgb.shape[:2]
        self.blobs, self.mask = find_blobs(rgb, load_rgb(empty_path))


def read_run(folder, empty, max_z=None):
    """The heights run's stills whose move showed, with a still of the empty plate at
    the same height whose move showed too (or the nearest one that did)."""
    folder, empty = Path(folder), Path(empty)
    rows = [json.loads(line) for line in open(folder / "log.jsonl")]
    bg = [json.loads(line) for line in open(empty / "log.jsonl")]
    bg = [r for r in bg if r["moved"]]
    shots = []
    for r in rows:
        if not r["moved"] or (max_z is not None and r["z"] > max_z):
            continue
        near = min(bg, key=lambda b: abs(b["z"] - r["z"]))
        shots.append(Shot(folder / r["file"], r["z"], empty / near["file"]))
    return shots


def post_points(posts, z_bed):
    """3D points around each post's top and bottom circles, (N, 2 * RING, 3), with Z from
    the nozzle's plane, for the bed z_bed mm below the nozzle."""
    a = np.linspace(0, 2 * np.pi, RING, endpoint=False)
    cx, cy, top, r = (posts[:, i][:, None] for i in range(4))
    x = cx + r * np.cos(a)
    y = cy + r * np.sin(a)
    upper = np.broadcast_to(top - z_bed, x.shape)
    lower = np.full_like(x, -z_bed)
    return np.concatenate([np.stack([x, y, upper], -1), np.stack([x, y, lower], -1)],
                          axis=1)


def axis_mid(posts, z_bed):
    return np.c_[posts[:, :2], posts[:, 2] / 2 - z_bed]


def silhouettes(cam, posts, z_bed):
    """The model's silhouette of each post: centroid (u, v), area in px, and whether the
    whole post is in view."""
    pts = post_points(posts, z_bed)
    n = len(posts)
    u, v, d = cam.project(pts.reshape(-1, 3))
    u, v, d = u.reshape(n, -1), v.reshape(n, -1), d.reshape(n, -1)
    h, w = cam.height, cam.width
    ok = (d > 1).all(1) & (u.min(1) > 0) & (u.max(1) < w - 1) & (v.min(1) > 0) & \
         (v.max(1) < h - 1)
    cen = np.full((n, 2), np.nan)
    area = np.zeros(n)
    for i in np.nonzero(ok)[0]:
        p = np.c_[u[i], v[i]]
        hull = p[ConvexHull(p).vertices]
        x0, y0 = hull[:, 0], hull[:, 1]
        x1, y1 = np.roll(x0, -1), np.roll(y0, -1)
        cross = x0 * y1 - x1 * y0
        a = cross.sum() / 2
        area[i] = abs(a)
        cen[i] = ((x0 + x1) * cross).sum() / (6 * a), ((y0 + y1) * cross).sum() / (6 * a)
    return cen, area, ok


def camera_with(base, names, vec):
    data = dict((n, getattr(base, n)) for n in Camera.NAMES)
    data.update(zip(names, map(float, vec)))
    return Camera(**data, width=base.width, height=base.height)


def guard(cam):
    """Residuals that grow when the lens's radius stops growing (or grows too slowly)
    anywhere out to GUARD radians off the axis."""
    t = np.linspace(0.0, GUARD, 61)
    slope = np.gradient(cam.radius(t), t)
    return 10.0 * np.clip(0.25 * cam.f - slope, 0, None) / cam.f * 100


# Coarse stage.

def coarse_residuals(vec, base, shots, posts, cap=40.0):
    """Per still: each post predicted in the frame to the nearest blob (zero for posts
    out of view), and each blob to the nearest post predicted in the frame, capped."""
    cam = camera_with(base, COARSE, vec)
    res = []
    for s in shots:
        u, v, d = cam.project(axis_mid(posts, s.z))
        h, w = s.shape
        seen = (d > 1) & (u > 0) & (u < w) & (v > 0) & (v < h)
        blobs = s.blobs[:, :2]
        d1 = np.zeros(len(posts))
        d2 = np.full(len(blobs), cap)
        if seen.any() and len(blobs):
            pred = np.c_[u, v][seen]
            d1[seen] = cKDTree(blobs).query(pred)[0]
            d2 = cKDTree(pred).query(blobs)[0]
        res.append(np.minimum(d1, cap))
        res.append(np.minimum(d2, cap))
    return np.concatenate(res + [guard(cam)])


def coarse_refine(start, shots, posts, caps=(80.0, 40.0, 15.0)):
    """The camera pulled onto the blobs from start, with a shrinking cap; returns it and
    its cost (the sum of squared residuals capped at 15 px)."""
    x0 = np.array([getattr(start, n) for n in COARSE])
    for cap in caps:
        sol = least_squares(coarse_residuals, x0, args=(start, shots, posts, cap),
                            loss="soft_l1", f_scale=cap / 4, x_scale="jac",
                            diff_step=1e-4, max_nfev=100)
        x0 = sol.x
    cam = camera_with(start, COARSE, x0)
    res = coarse_residuals(x0, start, shots, posts, 15.0)
    return cam, float(np.sum(np.minimum(res, 15.0) ** 2))


def coarse_fit(init, shots, posts, step, keep=16, top=3, verbose=True):
    """Starting cameras around init's position, each aimed at the grid's middle with a
    few focal lengths and headings, and a plain fisheye lens (no distortion terms, which
    would let a wrong match fit part of the frame); the ones that already fit best are
    pulled onto the blobs. The best few are then each moved by whole grid steps (up to
    two each way in X and Y) and pulled in again, and the best of all wins: moving the
    camera by a grid step reproduces a match shifted by one post exactly, so only the
    grid's edges tell the true match from a shifted one."""
    plain = dict(k1=0.0, k2=0.0, k3=0.0, k4=0.0, u0=init.width / 2, v0=init.height / 2,
                 width=init.width, height=init.height)
    mid = posts[:, :2].mean(0)
    depth = float(np.median([s.z for s in shots]))
    starts = []
    for dx in (-30, -15, 0, 15, 30):
        for dy in (-30, -15, 0, 15, 30):
            for dz in (-10, 0, 10):
                x, y, z = init.x + dx, init.y + dy, init.z + dz
                yaw = math.degrees(math.atan2(mid[0] - x, mid[1] - y))
                pitch = math.degrees(math.atan2(z + depth, math.hypot(mid[0] - x,
                                                                      mid[1] - y)))
                for f in (0.8 * init.f, init.f):
                    for turn in (-12, 0, 12):
                        starts.append(Camera(x=x, y=y, z=z, yaw=yaw + turn,
                                             pitch=pitch, roll=0.0, f=f, **plain))
    scored = []
    for cam in starts:
        vec = np.array([getattr(cam, n) for n in COARSE])
        res = coarse_residuals(vec, cam, shots, posts, 40.0)
        scored.append((float(np.sum(np.minimum(res, 40.0) ** 2)), cam))
    scored.sort(key=lambda s: s[0])
    tried = sorted((coarse_refine(cam, shots, posts) for _, cam in scored[:keep]),
                   key=lambda t: t[1])
    if verbose:
        print(f"  {len(starts)} starts; the best {keep} pulled in: cost "
              f"{tried[0][1]:.0f} to {tried[-1][1]:.0f}", file=sys.stderr)
    best = None
    for base, _ in tried[:top]:
        for dx in (-2, -1, 0, 1, 2):
            for dy in (-2, -1, 0, 1, 2):
                moved = camera_with(base, ("x", "y"),
                                    (base.x + dx * step, base.y + dy * step))
                cam, c = coarse_refine(moved, shots, posts, caps=(40.0, 15.0))
                if best is None or c < best[0]:
                    best = (c, cam)
    if verbose:
        print(f"  after grid shifts: cost {best[0]:.0f}", file=sys.stderr)
    return best[1]


# Fine stage.

def match(cam, shots, posts, use):
    """Pairs of (shot, post, blob) where the post's predicted silhouette has a blob of
    about its size at its centroid, alone within a radius of a third of the distance to
    the next predicted post. Returns (shot index, post index, measured u, v, offset u, v)
    rows, the offset being the silhouette's centroid less the projected axis midpoint."""
    rows = []
    for si, s in enumerate(shots):
        cen, area, ok = silhouettes(cam, posts, s.z)
        u, v, _ = cam.project(axis_mid(posts, s.z))
        idx = np.nonzero(ok & use)[0]
        if len(idx) < 2 or len(s.blobs) == 0:
            continue
        pc = cen[idx]
        near_post, _ = cKDTree(cen[ok]).query(pc, k=2)
        gate = near_post[:, 1] / 3
        tree = cKDTree(s.blobs[:, :2])
        dist, bi = tree.query(pc, k=2)
        for j, i in enumerate(idx):
            if dist[j, 0] > gate[j] or dist[j, 1] < gate[j]:
                continue  # nothing close, or two blobs close
            b = s.blobs[bi[j, 0]]
            # The mask leaves out a rim a few pixels wide; a blob much smaller or larger
            # than the silhouette is part of a post, or posts run together.
            if not 0.35 * area[i] < b[2] < 1.4 * area[i]:
                continue
            rows.append((si, i, b[0], b[1], cen[i, 0] - u[i], cen[i, 1] - v[i]))
    return np.array(rows).reshape(-1, 6)


def cell_weights(uv, w=1280):
    row, col = (uv[:, 1] // CELL).astype(int), (uv[:, 0] // CELL).astype(int)
    cells = row * (w // CELL + 1) + col
    counts = np.bincount(cells)
    wt = 1.0 / counts[cells]
    return wt / wt.mean()


def fine_residuals(vec, base, shots, posts, rows, sw):
    cam = camera_with(base, FINE, vec)
    si = rows[:, 0].astype(int)
    pi = rows[:, 1].astype(int)
    zs = np.array([shots[i].z for i in si])
    mid = np.c_[posts[pi, :2], posts[pi, 2] / 2 - zs]
    u, v, d = cam.project(mid)
    du = np.where(d > 1, u + rows[:, 4] - rows[:, 2], 100.0)
    dv = np.where(d > 1, v + rows[:, 5] - rows[:, 3], 100.0)
    return np.concatenate([sw * du, sw * dv, guard(cam)])


def fine_fit(start, shots, posts, use, rounds=6, verbose=True):
    cam = start
    prev = None
    for rnd in range(rounds):
        rows = match(cam, shots, posts, use)
        if len(rows) < 20:
            sys.exit(f"only {len(rows)} posts matched: is --init near the camera?")
        key = set(map(tuple, rows[:, :2].astype(int)))
        sw = np.sqrt(cell_weights(rows[:, 2:4]))
        x0 = np.array([getattr(cam, n) for n in FINE])
        sol = least_squares(fine_residuals, x0, args=(cam, shots, posts, rows, sw),
                            loss="soft_l1", f_scale=2.0, x_scale="jac", diff_step=1e-5,
                            max_nfev=300)
        cam = camera_with(cam, FINE, sol.x)
        err = errors(cam, shots, posts, rows)
        if verbose:
            print(f"  round {rnd + 1}: {len(rows)} matches, median {np.median(err):.2f} "
                  f"px, 95% {np.percentile(err, 95):.2f} px", file=sys.stderr)
        if prev is not None and key == prev:
            break
        prev = key
    return cam, rows


def errors(cam, shots, posts, rows):
    si = rows[:, 0].astype(int)
    pi = rows[:, 1].astype(int)
    zs = np.array([shots[i].z for i in si])
    u, v, _ = cam.project(np.c_[posts[pi, :2], posts[pi, 2] / 2 - zs])
    return np.hypot(u + rows[:, 4] - rows[:, 2], v + rows[:, 5] - rows[:, 3])


def default_hold_out(posts):
    """About one post in five around the grid's edge, plus a few inside it."""
    x, y = posts[:, 0], posts[:, 1]
    edge = ((x - x.min() < 1) | (x.max() - x < 1) | (y - y.min() < 1) |
            (y.max() - y < 1))
    ring = np.nonzero(edge)[0]
    # Order the edge posts around the grid, then take every fifth.
    ang = np.arctan2(y[ring] - y.mean(), x[ring] - x.mean())
    ring = ring[np.argsort(ang)]
    held = list(ring[2::5])
    inner = np.nonzero(~edge)[0]
    held += list(inner[:: max(1, len(inner) // 4)][:4])
    out = np.zeros(len(posts), bool)
    out[held] = True
    return out


def report(cam, shots, posts, rows, label):
    err = errors(cam, shots, posts, rows)
    print(f"{label}: {len(rows)} matches over {len(set(rows[:, 1].astype(int)))} posts; "
          f"median {np.median(err):.2f} px, 90% {np.percentile(err, 90):.2f} px, 99% "
          f"{np.percentile(err, 99):.2f} px, worst {err.max():.1f} px")
    # By part of the frame: thirds across and down.
    u, v = rows[:, 2], rows[:, 3]
    col = np.minimum((u / (cam.width / 3)).astype(int), 2)
    row = np.minimum((v / (cam.height / 3)).astype(int), 2)
    names = ("top", "middle", "bottom")
    for r in range(3):
        cells = []
        for c in range(3):
            m = (row == r) & (col == c)
            cells.append(f"{np.median(err[m]):5.2f} ({m.sum():4d})" if m.any()
                         else "    -       ")
        print(f"  {names[r]:6s} third, left to right: " + "   ".join(cells))
    return err


def overlay(cam, shot, posts, path):
    """The still, its post mask in green, and the model's silhouettes in red."""
    rgb = load_rgb(shot.path)
    rgb[shot.mask] = 0.6 * rgb[shot.mask] + 0.4 * np.array([0, 255, 0])
    im = Image.fromarray(rgb.astype(np.uint8))
    dr = ImageDraw.Draw(im)
    pts = post_points(posts, shot.z)
    n = len(posts)
    u, v, d = cam.project(pts.reshape(-1, 3))
    u, v, d = u.reshape(n, -1), v.reshape(n, -1), d.reshape(n, -1)
    for i in range(n):
        if (d[i] <= 1).any():
            continue
        for half in (slice(0, RING), slice(RING, 2 * RING)):
            ring = list(zip(u[i, half], v[i, half]))
            dr.line(ring + ring[:1], fill=(255, 40, 40), width=1)
    im.save(path)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("gcode", help="the marker print's G-code (.gcode or .gcode.3mf)")
    ap.add_argument("posts_dir", help="the heights run with the posts on the plate")
    ap.add_argument("--empty", required=True, help="the heights run on the empty plate")
    ap.add_argument("--init", required=True, help="a camera JSON to start from")
    ap.add_argument("--max-z", type=float, help="leave out stills with the bed lower")
    ap.add_argument("--hold-out", default="edge",
                    help="posts to leave out of the first fit and check it on: 'edge' "
                    "(the default), 'none', or X,Y;X,Y;... in G-code mm")
    ap.add_argument("--show", metavar="DIR", help="write overlays of a few stills here")
    ap.add_argument("-o", "--out", default="camera.json")
    args = ap.parse_args()

    posts = posts_from_gcode(toolpath.load(args.gcode))
    print(f"{len(posts)} posts, {2 * posts[:, 3].mean():.2f} mm across, top at "
          f"{posts[:, 2].max():.2f} mm", file=sys.stderr)
    shots = read_run(args.posts_dir, args.empty, args.max_z)
    print(f"{len(shots)} stills, bed {shots[0].z:g} to {shots[-1].z:g} mm below the "
          f"nozzle; {sum(len(s.blobs) for s in shots)} blobs", file=sys.stderr)

    if args.hold_out == "edge":
        held = default_hold_out(posts)
    elif args.hold_out == "none":
        held = np.zeros(len(posts), bool)
    else:
        want = [tuple(map(float, p.split(","))) for p in args.hold_out.split(";")]
        held = np.array([any(math.dist(p[:2], q) < 1 for q in want) for p in posts])

    start = Camera.load(args.init)
    print("coarse fit:", file=sys.stderr)
    step = float(np.median(np.diff(np.unique(np.round(posts[:, 0])))))
    cam = coarse_fit(start, shots[::8], posts, step)
    print("  " + ", ".join(f"{n} {getattr(cam, n):.4g}" for n in COARSE),
          file=sys.stderr)

    print("fit without the held-out posts:", file=sys.stderr)
    cam, rows = fine_fit(cam, shots, posts, ~held)
    report(cam, shots, posts, rows, "fitted posts")
    if held.any():
        check = match(cam, shots, posts, held)
        if len(check):
            report(cam, shots, posts, check, "held-out posts")
        print("refit with every post:", file=sys.stderr)
        cam, rows = fine_fit(cam, shots, posts, np.ones(len(posts), bool))
        report(cam, shots, posts, rows, "all posts")

    corner = max(math.hypot(x - cam.u0, y - cam.v0)
                 for x in (0, cam.width) for y in (0, cam.height))
    t = np.linspace(0, math.pi / 2, 1571)
    reach = t[np.argmax(cam.radius(t) >= corner)] if (cam.radius(t) >= corner).any() \
        else float("nan")
    print("camera: " + ", ".join(f"{n} {getattr(cam, n):.5g}" for n in Camera.NAMES))
    print(f"the frame's farthest corner is {math.degrees(reach):.1f} degrees off the "
          f"axis; the lens grows out to {math.degrees(cam.theta_max()):.1f}")
    cam.save(args.out, fitted_from=dict(gcode=str(args.gcode), posts=str(args.posts_dir),
                                        empty=str(args.empty), matches=len(rows)))
    print(f"wrote {args.out}")
    if args.show:
        out = Path(args.show)
        out.mkdir(parents=True, exist_ok=True)
        for s in shots[:: max(1, len(shots) // 6)]:
            overlay(cam, s, posts, out / f"fit-z{s.z:05.1f}.png")
        print(f"overlays in {out}")


if __name__ == "__main__":
    main()
