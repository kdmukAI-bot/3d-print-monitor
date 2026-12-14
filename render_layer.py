#!/usr/bin/env python3
"""Render a print as it should look at a given layer, from the printer camera's
viewpoint, and set it beside and over the camera's still.

    render_layer.py JOB.gcode --camera camera.json --layer 243 --still now.jpg -o out.png

The render is drawn from the G-code: every extrusion line up to the end of the layer, as
a strip of plastic with the line's width and the layer's height, seen through the fitted
camera (see fit_camera.py). The bed has dropped by the layer's height, so the printed
part sits just under the nozzle's plane. The printable area's outline is drawn at the
bed's height.
"""
import argparse

import numpy as np
from PIL import Image, ImageDraw

import toolpath
from camera import Camera

STEP = 0.2  # mm between points along each line
# Toward the P1S's main light, a bar along the left wall about level with the gantry's
# underside: from the part, about 20 degrees above level.
LEFT_WALL_LIGHT = np.array([-1.0, 0.0, 0.36]) / np.hypot(1.0, 0.36)

# Feature colors for --color feature, close to the slicers' previews.
FEATURE_COLORS = {
    "Outer wall": (255, 140, 0), "Inner wall": (255, 214, 60),
    "Sparse infill": (176, 40, 40), "Internal solid infill": (160, 60, 200),
    "Solid infill": (160, 60, 200), "Top surface": (230, 40, 40),
    "Bottom surface": (110, 110, 230), "Bridge": (60, 140, 230),
    "Internal Bridge": (60, 140, 230), "Gap infill": (240, 240, 240),
    "Brim": (40, 190, 170), "Skirt": (40, 190, 170), "Support": (60, 200, 60),
    "Support interface": (40, 140, 40), "Custom": (200, 200, 200),
}


def filament_colors(tp):
    """Each filament's color from the slicer's settings, as RGB, in the order of the
    G-code's T numbers (tp.tool)."""
    out = []
    for raw in tp.settings.get("filament_colour", "#FFFFFF").split(";"):
        raw = raw.strip().lstrip("#")
        try:
            out.append(tuple(int(raw[i:i + 2], 16) for i in (0, 2, 4)))
        except ValueError:
            out.append((255, 255, 255))
    return out


def filament_color(tp):
    """The color of the filament that lays the most plastic, as RGB. The first one in
    the slicer's list may not be used at all."""
    colors = filament_colors(tp)
    if len(tp.tool):
        length = np.hypot(tp.x1 - tp.x0, tp.y1 - tp.y0) * tp.width * tp.height
        used = int(np.argmax(np.bincount(tp.tool, weights=length)))
        if used < len(colors):
            return colors[used]
    return colors[0]


def surface_points(tp, layer, step=STEP, first=0):
    """Points on the top and both sides of every line printed from layer first (0: the
    start G-code's prime line too) to the end of layer, with Z from the nozzle's plane at
    that layer once it is done (Toolpath.nozzle_z): (points, normals, feature index)."""
    t = tp.select((tp.layer >= first) & (tp.layer <= layer))
    z_nozzle = tp.nozzle_z(layer)
    seg = np.hypot(t.x1 - t.x0, t.y1 - t.y0)
    n = np.maximum(1, np.ceil(seg / step)).astype(np.int64)
    idx = np.repeat(np.arange(len(seg)), n)
    frac = (np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n) + 0.5) / n[idx]
    px = t.x0[idx] + (t.x1 - t.x0)[idx] * frac
    py = t.y0[idx] + (t.y1 - t.y0)[idx] * frac
    nx = -(t.y1 - t.y0)[idx] / (seg[idx] + 1e-9)
    ny = (t.x1 - t.x0)[idx] / (seg[idx] + 1e-9)
    half = t.width[idx] / 2
    top = t.z[idx] - z_nozzle
    mid = top - t.height[idx] / 2
    zeros = np.zeros_like(px)
    pts = np.concatenate([np.c_[px, py, top],
                          np.c_[px + nx * half, py + ny * half, mid],
                          np.c_[px - nx * half, py - ny * half, mid]])
    normals = np.concatenate([np.c_[zeros, zeros, zeros + 1], np.c_[nx, ny, zeros],
                              np.c_[-nx, -ny, zeros]])
    feats = np.tile(t.feature[idx], 3)
    return pts, normals, feats


def render(cam, pts, normals, colors):
    """Draw points as small splats with a depth buffer: (rgb float image, coverage mask,
    height image). The height image holds each covered pixel's Z (from the nozzle's
    plane), NaN elsewhere."""
    w, h = cam.width, cam.height
    u, v, depth = cam.project(pts)
    # The P1S's chamber lights: the main strip along the left wall, and strips under the
    # ceiling's edges shining down.
    shade = (0.3 + 0.5 * np.clip(normals @ LEFT_WALL_LIGHT, 0, 1)
             + 0.3 * np.clip(normals[:, 2], 0, 1))
    rgb_pts = colors * np.clip(shade, 0, 1.1)[:, None]
    zbuf = np.full(w * h, np.inf)
    cols, idxs, depths, zs = [], [], [], []
    for du in (0, 1):
        for dv in (0, 1):
            x = np.floor(u - 0.5).astype(np.int64) + du
            y = np.floor(v - 0.5).astype(np.int64) + dv
            ok = (depth > 1) & (x >= 0) & (x < w) & (y >= 0) & (y < h)
            i = y[ok] * w + x[ok]
            np.minimum.at(zbuf, i, depth[ok])
            idxs.append(i)
            depths.append(depth[ok])
            cols.append(rgb_pts[ok])
            zs.append(pts[ok, 2])
    img = np.zeros((w * h, 3))
    height = np.full(w * h, np.nan)
    for i, d, c, z in zip(idxs, depths, cols, zs):
        win = d <= zbuf[i] + 1e-6
        img[i[win]] = c[win]
        height[i[win]] = z[win]
    covered = np.isfinite(zbuf)
    return img.reshape(h, w, 3), covered.reshape(h, w), height.reshape(h, w)


def plate_outline(cam, z_nozzle, area=(0.0, 0.0, 256.0, 256.0), step=2.0):
    """The printable area's edges at the bed's height, as image polylines."""
    x0, y0, x1, y1 = area
    lines = []
    for (ax, ay), (bx, by) in (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)),
                               ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))):
        n = int(max(abs(bx - ax), abs(by - ay)) / step) + 1
        t = np.linspace(0, 1, n)
        p = np.c_[ax + (bx - ax) * t, ay + (by - ay) * t, np.full(n, -z_nozzle)]
        u, v, d = cam.project(p)
        lines.append([(a, b) for a, b, c in zip(u, v, d) if c > 1])
    return lines


def outline_of(mask):
    """The coverage mask's boundary pixels."""
    inner = mask.copy()
    inner[1:] &= mask[:-1]
    inner[:-1] &= mask[1:]
    inner[:, 1:] &= mask[:, :-1]
    inner[:, :-1] &= mask[:, 1:]
    return mask & ~inner


def compose(still, rgb, covered, cam, z_nozzle, title):
    """A 2 x 2 panel: the still and the render on top, the render over the still and a
    closer view of the part below."""
    h, w = covered.shape
    base = np.asarray(still.convert("RGB").resize((w, h)), dtype=float)
    render_img = np.where(covered[..., None], rgb, 24.0)
    over = base.copy()
    over[covered] = 0.5 * base[covered] + 0.5 * rgb[covered]
    over[outline_of(covered)] = (0, 255, 255)
    over_im = Image.fromarray(over.clip(0, 255).astype(np.uint8))
    rend_im = Image.fromarray(render_img.clip(0, 255).astype(np.uint8))
    for im in (over_im, rend_im):
        d = ImageDraw.Draw(im)
        for line in plate_outline(cam, z_nozzle):
            if len(line) > 1:
                d.line(line, fill=(255, 220, 0), width=1)
    ys, xs = np.nonzero(covered)
    if len(xs):
        cx, cy = (xs.min() + xs.max()) / 2, (ys.min() + ys.max()) / 2
        span = max(xs.max() - xs.min(), (ys.max() - ys.min()) * w / h) * 1.3 + 40
        bw, bh = min(span, w), min(span, w) * h / w
        cx = min(max(cx, bw / 2), w - bw / 2)  # keep the box inside the frame
        cy = min(max(cy, bh / 2), h - bh / 2)
        box = (int(cx - bw / 2), int(cy - bh / 2), int(cx + bw / 2), int(cy + bh / 2))
        zoom = over_im.crop(box).resize((w, h), Image.LANCZOS)
    else:
        zoom = over_im
    panel = Image.new("RGB", (2 * w, 2 * h + 28), (16, 16, 16))
    panel.paste(still.convert("RGB").resize((w, h)), (0, 28))
    panel.paste(rend_im, (w, 28))
    panel.paste(over_im, (0, h + 28))
    panel.paste(zoom, (w, h + 28))
    ImageDraw.Draw(panel).text((8, 8), title, fill=(230, 230, 230))
    return panel


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("gcode", help="the job's G-code (.gcode or .gcode.3mf)")
    ap.add_argument("--camera", required=True, help="the fitted camera (camera.json)")
    ap.add_argument("--layer", type=int, required=True,
                    help="the layer the printer reports (from 1)")
    ap.add_argument("--still", help="the camera's still at that layer, to compare with")
    ap.add_argument("--color", choices=("filament", "feature"), default="filament")
    ap.add_argument("-o", "--out", default="render.png")
    args = ap.parse_args()

    tp = toolpath.load(args.gcode)
    cam = Camera.load(args.camera)
    layer = min(args.layer, tp.layers)
    pts, normals, feats = surface_points(tp, layer)
    if args.color == "feature":
        table = np.array([FEATURE_COLORS.get(n, (200, 200, 200)) for n in tp.features],
                         dtype=float)
        colors = table[feats]
    else:
        colors = np.tile(np.array(filament_color(tp), dtype=float), (len(pts), 1))
    rgb, covered, _ = render(cam, pts, normals, colors)
    z_nozzle = tp.layer_z[layer]
    if args.still:
        title = (f"layer {layer} of {tp.layers} (nozzle at {z_nozzle:.1f} mm): still, "
                 f"render, render over the still, closer")
        compose(Image.open(args.still), rgb, covered, cam, z_nozzle, title).save(args.out)
    else:
        img = np.where(covered[..., None], rgb, 24.0).clip(0, 255).astype(np.uint8)
        Image.fromarray(img).save(args.out)
    print(f"wrote {args.out} ({len(pts)} points)")


if __name__ == "__main__":
    main()
