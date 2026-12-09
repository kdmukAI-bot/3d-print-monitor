#!/usr/bin/env python3
"""Render the print in progress as it should look now, beside the camera's still, and
score how well they match: the current layer and still from Home Assistant, the job's
G-code from the ha-bambulab integration's cache.

    render_now.py -o now.png
    render_now.py --gcode job.gcode.3mf -o now.png    # G-code from elsewhere

The camera's model comes from ~/.config/print-watch/camera.json (fit_camera.py), or
cameras/p1s.json beside this script.
"""
import argparse
import sys
import urllib.parse
from pathlib import Path

from PIL import Image

import compare
import print_watch as pw
import render_layer
import toolpath
from camera import Camera

HERE = Path(__file__).resolve().parent
GCODE_CACHE = pw.STATE / "gcode"


def fetch_gcode():
    """The current job's G-code, downloaded once from Home Assistant into the cache.

    ha-bambulab 2.4 keeps the job's file under /local/media/ha-bambulab/<serial>/prints/
    and names it in the gcode_file_downloaded sensor. (Its 3.0 release moves that cache;
    pass --gcode then.)"""
    name = pw.state("sensor", "gcode_file_downloaded")
    serial = pw.state("sensor", "serial_number")
    if not name or not serial or name in ("unknown", "unavailable"):
        sys.exit("Home Assistant names no downloaded G-code for this print; use --gcode")
    path = GCODE_CACHE / Path(name).name
    if not path.exists():
        GCODE_CACHE.mkdir(parents=True, exist_ok=True)
        url = (f"/local/media/ha-bambulab/{urllib.parse.quote(serial)}/prints/"
               f"{urllib.parse.quote(Path(name).name)}")
        path.write_bytes(pw.ha(url, raw=True))
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--gcode", help="the job's G-code, instead of Home Assistant's copy")
    ap.add_argument("--camera", help="the camera's model (default: see above)")
    ap.add_argument("--config", default=str(pw.CONFIG), help="the settings file")
    ap.add_argument("--color", choices=("filament", "feature"), default="filament")
    ap.add_argument("-o", "--out", default="now.png")
    args = ap.parse_args()
    pw.load_config(args.config)

    cam_path = args.camera or next(p for p in (Path(pw.CONFIG).parent / "camera.json",
                                               HERE / "cameras" / "p1s.json") if p.exists())
    cam = Camera.load(cam_path)
    layer = pw.state("sensor", "current_layer")
    still = pw.snapshot()
    if layer is None or still is None:
        sys.exit("can't read the layer or the still from Home Assistant")
    layer = int(float(layer))
    tp = toolpath.load(args.gcode or fetch_gcode())
    if layer not in tp.layer_z:
        sys.exit(f"the printer reports layer {layer}; the G-code has 1 to {tp.layers}")
    still_path = pw.save(still, f"render-L{layer}")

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
