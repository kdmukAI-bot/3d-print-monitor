#!/usr/bin/env python3
"""Score how well a camera still matches the print as it should look, without color
matching: render the part as the G-code says it should be at the reported layer, take the
edges of its outline, and count how many of them the still shows at the same place,
facing the same way.

    compare.py JOB.gcode --camera camera.json --still now.jpg:243 --save marked.png

The toolhead's position at the moment of a still isn't known, but it never reaches below
the nozzle's plane, and the camera sits only a little above that plane. So the toolhead
can only hide things just under the plane: outline edges less than --clear mm below it
are left out, and the rest are in plain view wherever the toolhead is. Edges more than
--depth mm below it are left out too: by then the bed has carried them low in the frame,
where the lens's model is least exact, and a failure shows near the top anyway. A part
that falls, shifts, or stops growing loses support along its outline; a still from early
in a print, with nothing yet that far down, has nothing to score.

The toolhead can still stand between the camera and the part (printing the near side of
a wide part, or another part nearer the camera). With the toolhead library built
(toolhead.py), the toolhead is found in the still, and edges it may cover, its blur
included, are left out of the score as well.
"""
import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage as ndi

import parked
import render_layer
import toolhead
import toolpath
from camera import Camera

CLEAR = 8.0  # mm below the nozzle's plane before an edge counts (see the docstring)
DEPTH = 50.0  # mm below the nozzle's plane past which edges aren't scored
REACH = 3  # px either side of an expected edge to look for the still's edge
CONTRAST = 4.0  # an edge counts as seen when this many times the frame's median gradient


def gradient(rgb):
    """The still's brightness gradient, after filters that quiet the textured plate's
    glints."""
    g = rgb.astype(np.float32) @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    g = ndi.gaussian_filter(ndi.median_filter(g, 3), 1.0)
    return ndi.sobel(g, axis=1), ndi.sobel(g, axis=0)


def expected_edges(covered, height, clear=CLEAR, depth=DEPTH):
    """Outline pixels of the render from clear to depth mm below the nozzle's plane, and
    their outward normals."""
    edge = render_layer.outline_of(covered) & (height <= -clear) & (height >= -depth)
    soft = ndi.gaussian_filter(covered.astype(np.float32), 1.5)
    gy, gx = np.gradient(soft)
    ys, xs = np.nonzero(edge)
    nx, ny = -gx[ys, xs], -gy[ys, xs]
    norm = np.hypot(nx, ny) + 1e-9
    return xs, ys, nx / norm, ny / norm


def support(gx, gy, xs, ys, nx, ny, reach=REACH):
    """For each expected edge pixel, the strongest still gradient across the edge within
    reach pixels along its normal."""
    best = np.zeros(len(xs), dtype=np.float32)
    for o in range(-reach, reach + 1):
        px, py = xs + o * nx, ys + o * ny
        sx = ndi.map_coordinates(gx, [py, px], order=1, mode="nearest")
        sy = ndi.map_coordinates(gy, [py, px], order=1, mode="nearest")
        best = np.maximum(best, np.abs(sx * nx + sy * ny))
    return best


def toolhead_mask(lib, tp, layer, image):
    """Pixels of a still (PIL image) of the given layer that the toolhead and gantry may
    cover, blur included, with the reach limited to where that layer's toolpath goes."""
    i, _, _ = lib.locate(image)
    m = tp.layer == layer
    allowed = None
    if m.any():
        allowed = lib.over(np.r_[np.c_[tp.x0[m], tp.y0[m]], np.c_[tp.x1[m], tp.y1[m]]])
    return lib.mask(i, frame=image.size, allowed=allowed)


def score(tp, cam, still_path, layer, clear=CLEAR, shift=(0.0, 0.0), save=None,
          depth=DEPTH, lib=None):
    """(share of expected outline edges the still shows, number of edges scored, number
    left out as hidden by the toolhead). lib, a toolhead.Library, masks the toolhead."""
    if layer not in tp.layer_z:
        return None, 0, 0
    image = Image.open(still_path).convert("RGB")
    cam.check_size(image.size, still_path)
    # The part only: the prime line can't fail, and a part moved along it would still
    # find the line's edges.
    pts, normals, feats = render_layer.surface_points(tp, layer, first=1)
    pts[:, 0] += shift[0]
    pts[:, 1] += shift[1]
    colors = np.full((len(pts), 3), 200.0)
    _, covered, height = render_layer.render(cam, pts, normals, colors)
    rgb = np.asarray(image)
    gx, gy = gradient(rgb)
    xs, ys, nx, ny = expected_edges(covered, height, clear, depth)
    hidden = np.zeros(len(xs), bool)
    if lib is not None and len(xs):
        hidden = toolhead_mask(lib, tp, layer, image)[ys, xs]
    if save:
        im = image.copy()
        d = ImageDraw.Draw(im)
        for x, y in zip(xs[hidden], ys[hidden]):
            d.point((int(x), int(y)), fill=(0, 128, 255))
    keep = ~hidden
    xs, ys, nx, ny = xs[keep], ys[keep], nx[keep], ny[keep]
    if len(xs) == 0:
        if save:
            im.save(save)
        return None, 0, int(hidden.sum())
    s = support(gx, gy, xs, ys, nx, ny)
    seen = s > CONTRAST * np.median(np.hypot(gx, gy))
    if save:
        for x, y, ok in zip(xs, ys, seen):
            d.point((int(x), int(y)), fill=(0, 255, 0) if ok else (255, 0, 0))
        im.save(save)
    return float(seen.mean()), len(xs), int(hidden.sum())


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("gcode", help="the job's G-code (.gcode or .gcode.3mf)")
    ap.add_argument("--camera", required=True, help="the fitted camera (camera.json)")
    ap.add_argument("--still", action="append", required=True, metavar="JPEG:LAYER")
    ap.add_argument("--clear", type=float, default=CLEAR,
                    help="mm below the nozzle's plane before an edge counts")
    ap.add_argument("--depth", type=float, default=DEPTH,
                    help="mm below the nozzle's plane past which edges aren't scored")
    ap.add_argument("--shift", type=float, nargs=2, default=(0.0, 0.0), metavar=("X", "Y"),
                    help="move the expected part by this many mm (to test the score)")
    ap.add_argument("--save", help="mark the expected edges on the still (one still "
                    "only): green seen, red missing, blue hidden by the toolhead")
    ap.add_argument("--toolhead", default=str(toolhead.LIBRARY),
                    help="the toolhead library (toolhead.py build), to leave out edges "
                    "the toolhead may cover; used when it exists")
    ap.add_argument("--no-toolhead", action="store_true",
                    help="score without the toolhead library")
    args = ap.parse_args()
    text = toolpath.read_text(args.gcode)
    tp = toolpath.parse(text)
    try:
        cam = Camera.load(args.camera, sliding=True)
        cam.check_bed(parked.slides(text), args.camera)
        parks = parked.parks(text) if cam.mount else {}
    except ValueError as e:
        sys.exit(str(e))
    lib = None
    if not args.no_toolhead and not cam.mount:  # a sliding bed's stills are of it parked
        if Path(args.toolhead).exists():
            lib = toolhead.Library.load(args.toolhead)
        else:
            print(f"no toolhead library at {args.toolhead}; edges the toolhead covers "
                  "count as missing", file=sys.stderr)
    for item in args.still:
        path, layer = item.rsplit(":", 1)
        view = cam
        if cam.mount:
            if int(layer) not in parks:
                sys.exit(f"the G-code takes no time-lapse picture in layer {layer}")
            view = cam.parked(parks[int(layer)], tp.nozzle_z(int(layer)))
        try:
            share, n, hidden = score(tp, view, path, int(layer), args.clear, args.shift,
                                     args.save, args.depth, lib)
        except ValueError as e:
            sys.exit(str(e))
        note = f", {hidden} hidden by the toolhead" if lib is not None else ""
        if share is None and hidden:
            print(f"layer {int(layer):4d}: all {hidden} outline edges hidden by the "
                  f"toolhead  {path}")
        elif share is None:
            print(f"layer {int(layer):4d}: nothing yet {args.clear:g} mm below the "
                  f"nozzle  {path}")
        else:
            print(f"layer {int(layer):4d}: {100 * share:5.1f}% of {n} outline edges "
                  f"seen{note}  {path}")


if __name__ == "__main__":
    main()
