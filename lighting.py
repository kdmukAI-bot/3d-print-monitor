#!/usr/bin/env python3
"""How the chamber's lights fall on a print, for the live page's pictures (composite.py):
lamps in fixed places, each with a brightness and color fitted to a still of a finished
print, and the shadows that the print casts.

    lighting.py JOB.gcode.3mf STILL [--camera camera.json] [-o lights.json]

STILL is a still of the finished print, taken after the toolhead parks and before the bed
drops: the monitor keeps the one it sent with its finish message, as
~/.cache/3d-print-monitor/*-finish.jpg. A plain, light-colored print works best. The fit
goes to ~/.local/share/3d-print-monitor/lights.json, with a picture beside it that sets
the still against the fit. Without a fit of your own, the one made in one P1S
(cameras/p1s-lights.json) is used.
"""
import argparse
import dataclasses
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage as ndi

import render_fast
from camera import Camera

HERE = Path(__file__).resolve().parent
FIT = Path.home() / ".local" / "share" / "3d-print-monitor" / "lights.json"
SHARED = HERE / "cameras" / "p1s-lights.json"
CEILING = 120.0  # mm above the nozzle's plane, a guess
BAR = [(-32.0, y, 21.0) for y in (55, 85, 115, 145, 175, 205)]  # along the left wall
STRIPS = ([(-25.0, y, CEILING) for y in (20, 130, 240)] + [(285.0, y, CEILING) for y in (20, 130, 240)]
          + [(x, -25.0, CEILING) for x in (60, 190)] + [(x, 285.0, CEILING) for x in (60, 190)])
# Each lamp's X, Y, Z in mm; then two lights from no one place
LIGHTS = np.array(BAR + STRIPS)
NAMES = ([f"bar, Y {p[1]:g}" for p in BAR] + [f"ceiling, X {p[0]:g} Y {p[1]:g}" for p in STRIPS]
         + ["all around", "from above"])
SHADOW = 1400  # the shadow maps' size, pixels each way


def load(path=None):
    """(each light's linear R, G, B power, in NAMES's order; the file it came from)."""
    for p in (Path(path),) if path else (FIT, SHARED):
        if p.exists():
            given = dict((x["light"], x["rgb"]) for x in json.loads(p.read_text())["power"])
            if set(given) == set(NAMES):
                return np.array([given[n] for n in NAMES], np.float32), p
    raise FileNotFoundError(f"no lighting fit: {path or FIT}")


def save(power, path, note):
    rows = ",\n".join(f'  {{"light": {json.dumps(n)}, "rgb": {json.dumps([round(float(v), 5) for v in r])}}}'
                       for n, r in zip(NAMES, power))
    path.write_text(f'{{\n "note": {json.dumps(note)},\n "power": [\n{rows}\n ]\n}}\n')


def linear(a):
    """sRGB to linear light, 0 to 1."""
    a = np.asarray(a, np.float32) / 255
    return np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)


def screen(a):
    """Linear light to sRGB, 0 to 255."""
    a = np.clip(a, 0, 1)
    return 255 * np.where(a <= 0.0031308, 12.92 * a, 1.055 * a ** (1 / 2.4) - 0.055)


class Surface:
    """One shell's nearest surface, as the camera sees it: what it covers, how far each
    pixel is, and its normals."""

    def __init__(self, cam, shell, layer, rays, blur, step=0.07, rows=3, threads=6, first=1, now=None):
        self.depth, _, _ = render_fast.picture(cam, shell, layer, step, first, threads=threads, rows=rows, now=now)
        self.cov = np.isfinite(self.depth)
        if not self.cov.any():
            self.normal = np.zeros_like(rays)
            return
        # Its points, smoothed a little within the surface, and their slope.
        along = self.depth / (rays @ np.array(cam.axes()[2], np.float32))
        near = ndi.distance_transform_edt(~self.cov, return_distances=False, return_indices=True)
        along = ndi.median_filter(along[tuple(near)], 3)
        p = rays * ndi.gaussian_filter(along, blur)[..., None]
        n = np.cross(np.gradient(p, axis=0), np.gradient(p, axis=1))
        n /= np.linalg.norm(n, axis=-1, keepdims=True) + 1e-9
        self.normal = np.where((n * rays).sum(-1, keepdims=True) > 0, -n, n)


def points_of(cam, surface, rays, pick):
    """The points in the chamber behind some pixels of a surface."""
    along = surface.depth[pick] / (rays[pick] @ np.array(cam.axes()[2], np.float32))
    return np.array([cam.x, cam.y, cam.z]) + rays[pick] * along[:, None]


def shadow_camera(at, middle):
    """A camera at a lamp, looking at the middle of the print."""
    d = np.array(middle) - at
    flat = np.hypot(d[0], d[1])
    half = SHADOW / 2
    return Camera(*map(float, at), yaw=float(np.degrees(np.arctan2(d[0], d[1]))),
                  pitch=float(np.degrees(np.arctan2(-d[2], flat))), roll=0.0, f=700.0, u0=half,
                  v0=half, width=SHADOW, height=SHADOW)


def shadow_maps(shells, layer, middle, threads=6):
    """For each lamp, (a camera in its place, how far it sees at each of its pixels)."""
    out = []
    for at in LIGHTS:
        cam = shadow_camera(at, middle)
        near = np.minimum.reduce([render_fast.picture(cam, s, layer, 0.2, 1, threads=threads)[0]
                                  for s in shells])
        out.append((cam, ndi.minimum_filter(near, 3)))
    return out


def arriving(points, normals, shells, layer, middle, slack=1.2, threads=6, maps=None):
    """(N, lights): the share of each lamp's light that reaches each point, with the
    shadows that the shells cast, then one column for light from all around and one from
    above. maps: shadow_maps's, if they are already there."""
    out = []
    for at, (cam, near) in zip(LIGHTS, maps or shadow_maps(shells, layer, middle, threads)):
        u, v, d = cam.project(points)
        x, y = (np.clip(np.floor(a).astype(int), 0, SHADOW - 1) for a in (u, v))
        seen = ((d <= 1) | (u < 0) | (v < 0) | (u >= SHADOW) | (v >= SHADOW)
                | (d < near[y, x] + slack))
        to = at - points
        r = np.linalg.norm(to, axis=1)
        out.append(seen * np.clip((to * normals).sum(1) / r, 0, 1) * (200 / r) ** 2)
    return np.c_[np.array(out).T, np.ones(len(points)), 0.5 + 0.5 * normals[:, 2]].astype(np.float32)


def fit(job, still, threads=6):
    """(each light's power, a picture setting the still against the fit, the match as a
    correlation for R, G, and B)."""
    from scipy.optimize import nnls
    shot = np.asarray(still.convert("RGB")).astype(np.float32)
    last, best = job.tp.layers, None
    sharp = ndi.gaussian_gradient_magnitude(shot.mean(-1), 1)
    # The bed goes down a little once the print is done.
    for drop in np.arange(0, 4.1, 0.25):
        cam = dataclasses.replace(job.cam, z=job.cam.z + drop)
        cov = np.isfinite(render_fast.picture(cam, job.shell, last, 0.2, 1, threads=threads, rows=2)[0])
        score = sharp[cov ^ ndi.binary_erosion(cov)].mean()
        if best is None or score > best[0]:
            best = score, cam
    cam = best[1]
    v, u = np.mgrid[0:cam.height, 0:cam.width]
    rays = cam.rays(u + 0.5, v + 0.5).astype(np.float32)
    whole = Surface(cam, job.shell, last, rays, 1.0, threads=threads)
    pick = ndi.binary_erosion(whole.cov, iterations=2)
    pts = points_of(cam, whole, rays, pick)
    a = arriving(pts, whole.normal[pick], [job.shell], last, pts.mean(0), threads=threads)
    real, ok = linear(shot)[pick], (shot[pick] < 246).all(-1)  # not what is too bright
    some = np.random.default_rng(1).permutation(np.nonzero(ok)[0])[:20000]
    power = np.array([nnls(a[some].astype(float), real[some, c].astype(float))[0]
                      for c in range(3)]).T
    made = a @ power
    match = [float(np.corrcoef(screen(made[ok][:, c]), shot[pick][ok][:, c])[0, 1]) for c in range(3)]
    im = shot * 0.25
    im[pick] = screen(made)
    ys, xs = np.nonzero(pick)
    box = (max(0, xs.min() - 40), max(0, ys.min() - 40), min(cam.width, xs.max() + 40),
           min(cam.height, ys.max() + 40))
    side = [a[box[1]:box[3], box[0]:box[2]] for a in (shot, im)]
    return power, Image.fromarray(np.concatenate(side, 1).clip(0, 255).astype(np.uint8)), match


def main():
    import toolpath
    from job import Job
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("gcode", help="the finished job's G-code (.gcode or .gcode.3mf)")
    ap.add_argument("still", help="a still of it, finished, before the bed drops")
    ap.add_argument("--camera", default=str(Path.home() / ".config" / "3d-print-monitor" / "camera.json"),
                    help="the fitted camera")
    ap.add_argument("-o", "--out", default=str(FIT), help="where to save the fit")
    args = ap.parse_args()
    if render_fast.LIB is None:
        sys.exit(render_fast.ERROR)
    job = Job(toolpath.read_text(args.gcode), Camera.load(args.camera))
    power, picture, match = fit(job, Image.open(args.still))
    for name, p in zip(NAMES, power):
        if p.max() > 0.002:
            print(f"  {name}: {np.round(p, 3)}")
    print("match with the still (correlation), R G B:", np.round(match, 2))
    out = Path(args.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    save(power, out, f"Fitted with lighting.py from {Path(args.still).name}: each light's linear "
         f"red, green, and blue power.")
    check = out.with_name(out.stem + "-check.jpg")
    picture.save(check, quality=92)
    print(f"wrote {out} and {check}")


if __name__ == "__main__":
    main()
