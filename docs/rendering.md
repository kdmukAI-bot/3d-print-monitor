# Rendering what should be there

The G-code says exactly where the plastic should be, and on the P1S the bed drops one
layer height per layer while the toolhead moves only in X and Y. So the layer being
printed always lies in the nozzle's plane, fixed in the camera's frame, and the part
printed so far sits just under it. With the camera's position, direction, and lens
known, the part can be drawn as it should look at any layer and compared with the still.
The checks without AI and the live page are built on this.

## What it needs

- **The G-code.** The printer keeps each job's file, and `render_now.py` fetches it from
  there. Any `.gcode` or `.gcode.3mf` from Bambu Studio or OrcaSlicer works too, arcs
  included.
- **The camera's model.** `cameras/p1s.json` is one P1S's fit, and enough to try the
  renderer and the comparison. Mounts and lenses vary, so fit your own, and fit again if
  the camera is bumped: see [calibration.md](calibration.md). The same calibration makes
  the toolhead library, which the comparison can use and the checks need.

## Render and compare

```
.venv/bin/python render_now.py -o now.png       # the print in progress
.venv/bin/python render_layer.py job.gcode.3mf --camera camera.json --layer 243 \
    --still still.jpg -o out.png                # any still; --color feature for slicer colors
.venv/bin/python compare.py job.gcode.3mf --camera camera.json --still still.jpg:243 \
    --save marked.png                           # edges: green seen, red missing, blue hidden
```

## How the comparison scores

It scores the share of the render's outline edges that the still shows at the same place,
facing the same way. Three kinds of edges are left out:

- **Near the nozzle's plane.** While the toolhead is over the part, it can hide only the
  outline within a few millimeters of the plane, so edges closer than `--clear` mm
  (default 8) are left out
  ([why](knowledge/p1s-camera.md#rule-what-the-toolhead-can-hide)).
- **Behind the toolhead.** The toolhead can also stand between the camera and the part:
  printing the near side of a wide part, or another part nearer the camera. With the
  toolhead library, the comparison finds the toolhead in the still and leaves out the
  edges it may cover, its motion blur included (`--no-toolhead` turns this off).
- **Deep below the plane.** Edges more than `--depth` mm below it (default 50): a part
  that falls or shifts shows near the top anyway.

## How well it works

On a 4.4 hour print (a white PETG column, with a round base and a triangular post), with
the camera fitted from the calibration markers (which never saw this print), the 34
stills from layer 69 to layer 496 scored 95 to 100%. The 9 later stills scored 78 to 91%:
by then the column's post stood in front of the chamber's white air filter box, and white
against white shows no edge. Stand-ins for failures scored far lower: the empty plate 1
to 13%, the expected part moved 5 mm 2 to 69% (median 10 to 17%), moved 10 mm 0 to 41%
(median 7 to 17%).

Layer 430 of that print (`render_layer.py`, cropped), which scored 100%: the still, and
the render drawn over it, outlined in cyan. The yellow line is the printable area's edges
at the bed's height.

![Layer 430 of the column print: the still, and the render over it](images/column-render-layer430.jpg)

## Limits

- The first 8 mm of a print have nothing far enough under the nozzle to score.
- A part that stops growing (a clog) shows slowly: its missing top has to sink 8 mm
  before it is scored, and on a straight-sided part the band from 8 to 50 mm looks much
  the same either way (a still scored as 57 layers further on still scored 70 to 80%).
- The camera's model is fitted to points from the nozzle's plane down to 200 mm below
  it. Above the plane (the frame's top third) nothing was measured, so it is only
  extended there.
- A light part loses its outline where it stands in front of the chamber's white air
  filter box, which lowers its score.
- A part that comes loose but stays in place, and strands, look like a good print to the
  comparison. (The checks without AI look for strands.)
- The comparison gives the whole plate one score, which barely moves when one thin part of
  many falls. The checks score each part.
- The render's shading only approximates the chamber's lights; the comparison uses
  outlines, not shading.

The camera's geometry, and the rules the comparison relies on:
[knowledge/p1s-camera.md](knowledge/p1s-camera.md).

## Files

| File | What it is |
|---|---|
| `render_layer.py` | Renders the print at a layer from the camera's viewpoint, beside the still. |
| `compare.py` | Scores a still against the render by its outline edges. |
| `render_now.py` | The above for the print in progress. |
| `camera.py` | The camera's model: position, direction, and a fisheye lens. |
| `job.py` | A print job part by part: the pixels and the outline each should have at a layer. |
| `toolpath.py` | Reads the printer's G-code (`.gcode` or `.gcode.3mf`) into extrusion segments. |
| `moves.py` | The nozzle's path in time, from the G-code's speeds and accelerations. |
| `progress.py` | How far into its layer the printer is, from the toolhead's places in the last stills. |
