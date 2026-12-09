#!/usr/bin/env python3
"""Render the print in progress as it should look now, beside the camera's still, and
score how well they match. The current layer, the still, and the job's G-code come from
the printer.

    render_now.py -o now.png
    render_now.py --gcode job.gcode.3mf -o now.png    # G-code from elsewhere

The camera's model comes from ~/.config/3d-print-monitor/camera.json (fit_camera.py), or
cameras/p1s.json beside this script.
"""
import argparse
import sys
from pathlib import Path

from PIL import Image

import compare
import monitor
import render_layer
import toolpath
from camera import Camera

HERE = Path(__file__).resolve().parent


def fetch_gcode():
    """The current job's file from the printer, saved."""
    try:
        data = monitor.PRINTER.job()
    except (OSError, EOFError, ValueError) as e:
        sys.exit(f"{e}; use --gcode")
    monitor.STATE.mkdir(parents=True, exist_ok=True)
    path = monitor.STATE / "job.gcode"
    path.write_bytes(data)
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--gcode", help="the job's G-code, instead of the printer's copy")
    ap.add_argument("--camera", help="the camera's model (default: see above)")
    ap.add_argument("--config", default=str(monitor.CONFIG), help="the settings file")
    ap.add_argument("--color", choices=("filament", "feature"), default="filament")
    ap.add_argument("-o", "--out", default="now.png")
    args = ap.parse_args()
    monitor.load_config(args.config)

    cam_path = args.camera or next(p for p in (Path(monitor.CONFIG).parent / "camera.json",
                                               HERE / "cameras" / "p1s.json") if p.exists())
    cam = Camera.load(cam_path)
    layer, still = monitor.printer()["layer"], monitor.snapshot()
    if layer is None or still is None:
        sys.exit("can't get the layer or a still from the printer")
    tp = toolpath.load(args.gcode or fetch_gcode())
    if layer not in tp.layer_z:
        sys.exit(f"the printer reports layer {layer}; the G-code has 1 to {tp.layers}")
    still_path = monitor.save(still, f"render-L{layer}")

    pts, normals, feats = render_layer.surface_points(tp, layer)
    if args.color == "feature":
        table = [render_layer.FEATURE_COLORS.get(n, (200, 200, 200)) for n in tp.features]
        colors = render_layer.np.array(table, dtype=float)[feats]
    else:
        colors = render_layer.np.tile(render_layer.np.array(
            render_layer.filament_color(tp), dtype=float), (len(pts), 1))
    rgb, covered, _ = render_layer.render(cam, pts, normals, colors)
    z_nozzle = tp.layer_z[layer]
    title = (f"layer {layer} of {tp.layers} (nozzle at {z_nozzle:.1f} mm): still, render, "
             f"render over the still, closer")
    render_layer.compose(Image.open(still_path), rgb, covered, cam, z_nozzle,
                         title).save(args.out)
    share, n, _ = compare.score(tp, cam, still_path, layer)
    if share is None:
        print(f"layer {layer}: nothing yet {compare.CLEAR:g} mm below the nozzle to score")
    else:
        print(f"layer {layer}: {100 * share:.1f}% of {n} outline edges seen")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
