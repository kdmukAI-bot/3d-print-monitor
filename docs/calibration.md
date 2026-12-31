# Calibrating the camera

3d-print-monitor draws the print as its G-code says it should look, from the chamber
camera's own viewpoint, and compares that drawing with the camera's still. For the drawing
to land on the real part, it needs a model of the camera: where it sits, where it points,
and how its fisheye lens bends the view. This page covers how that model is measured (the
calibration run and `fit_markers.py`), how to tell a good fit from a bad one, and what the
same run captures for finding the toolhead in a still.

One run calibrates one printer. Mounts and lenses vary a little from printer to printer,
so start from `cameras/p1s.json` but fit your own, and fit again if the camera gets
bumped.

## The idea

On a P1S the toolhead moves only in X and Y, and the bed drops as the print grows, so
the plane of the nozzle's tip stays fixed in the camera's frame. Points at known places
on the plate, seen with the bed at many known heights, give the camera known 3D points
over the whole lower two thirds of the frame: in its middle and at its edges, near the
lens and far from it. A calibration print supplies the points: 119 white posts, 8 mm
across and 5 mm tall, on a 24 mm grid out to the printable area's corners.

![The fitted model's outline of every post over a still](images/fit-bed-8mm.jpg)

*The fitted model's outline of every post (red), over a still with the bed 8 mm below
the nozzle. The nearest post is about 50 mm from the lens, the farthest about 350 mm.*

## What you need

- The printer idle, in Developer Mode, and with `~/.config/3d-print-monitor/config.toml`
  filled in, as for the monitor (see the README's setup). The monitor can keep running:
  it opens the camera only during a print.
- White or pale filament: the posts are found by being lighter than the plate.
- The darkest plate you have, if it's smooth and black. The run here used a speckled,
  textured plate, and most of the work in finding the posts goes into telling post from
  plate: the shaded side of a near post is darker than that plate, and the plate's glare
  can look like white plastic. White posts on a black plate would stand out everywhere.
  A glossy plate may mirror the posts, though, and a mirrored post would also read as
  post; that hasn't been tried. Use the same plate for the whole run: the posts are
  found by comparing each still with the empty plate's.
- About 4 hours of printer time, most of it the toolhead grid. The camera alone needs
  about 1.5 hours (steps 1 to 3).

## The run

`calibrate.py` sends the printer one G-code line at a time while it is idle, waits for the
camera to show the move, and keeps a still. Each phase writes its stills to a new folder
under `~/.local/share/3d-print-monitor/calibration/`, named by phase and time, with a
`log.jsonl` saying where the bed or toolhead was for each still. Without `--go`, a phase
only prints what it would send. Every move is checked against the phase's limits before it
is sent.

1. **The empty plate.** Right after any print, so the toolhead sits where the end G-code
   parks it (as it will in step 3), run `calibrate.py heights --go`. The bed steps from
   8 to 250 mm below the nozzle, 2 mm at a time, with a still at each height (about 10
   minutes). These stills show the plate as it looks without posts, for finding the posts
   and for [the empty plate's library](#the-empty-plates-library).
2. **The marker print.** `calibrate.py markers -o markers.stl` writes the posts as one
   model. Slice it with no brim and without arranging it (the posts must print where the
   model puts them), and print it (about 1 hour 10 minutes). Leave the posts on the
   plate, and keep the sliced file: the fit reads the posts' places from it.
3. **The posts.** `calibrate.py heights --go` again. The bed never comes closer than 8 mm
   to the nozzle, which clears the 5 mm posts wherever the toolhead is.
4. **The toolhead grid** (for the toolhead library; the camera fit doesn't need it).
   `calibrate.py toolhead --go` lowers the bed to its lowest, so nothing on the plate is
   in the way, and visits a quarter-inch grid over the printable area: 1661 points,
   about 2 hours 15 minutes.
5. **Blur sweeps** (for the blur test). `calibrate.py blur --go` sweeps the toolhead back
   and forth along X, along Y, and on both diagonals at 100, 250, and 500 mm/s, keeping
   every frame (about 12 minutes). It ends by revisiting three grid points, whose stills
   should match the grid's: if they don't, a fast sweep cost the motors steps.

Two things to watch:

- **The front-left corner.** The slicer keeps prints out of the corner at X 0 to 18,
  Y 0 to 28, and the toolhead can't go there either: its front cover hits the frame. The
  script refuses any move that ends in, or passes through, X below 20 with Y below 30.
- **After a restart** the printer knows neither X, Y, nor Z. Home X and Y with `G28 X`
  (as Bambu's own start G-code does) before the toolhead phases. Don't home Z with the
  posts on the plate: homing Z touches the nozzle to the plate. If the bed is already at
  its lowest, pass `--bed-low` and the script leaves Z alone.

## Fitting the camera

```
.venv/bin/python fit_markers.py markers.gcode.3mf \
    ~/.local/share/3d-print-monitor/calibration/heights-<posts> \
    --empty ~/.local/share/3d-print-monitor/calibration/heights-<empty> \
    --init cameras/p1s.json -o ~/.config/3d-print-monitor/camera.json --show overlays/
```

It takes about 4 minutes, in three parts.

**Finding the posts.** Each still is compared with the empty plate's still at the same
bed height. A pixel counts as post where it is smooth and the empty plate there is
speckled, or where it is clearly brighter than the empty plate. The first test catches
the shaded side of a post near the camera, which is darker than the plate around it; the
second catches the far posts, where the plate's speckle fades. Shadows also pass the
first test, but their blobs are darker than any post's and are dropped, as are blobs cut
by the frame's edge.

![Pixels found as posts, and the fitted outlines](images/detection-bed-60mm.jpg)

*Pixels found as post (green) and the fitted outlines (red), with the bed 60 mm below the
nozzle. The green patches below some posts on the left are shadows; their blobs are
dropped.*

**A first, rough fit.** The posts form a regular grid, and moving the camera by one grid
step draws the same picture with every post shifted to its neighbor's place. A fit
started even 40 mm from the true camera can settle on such a shifted match and look
nearly right. So the first fit starts from 450 cameras around the given one, with a
plain fisheye lens, pulls the best few onto the posts, and then tries each moved by whole
grid steps. Only the grid's edges (and the empty front-left corner) tell the true match
from a shifted one, and the true match is the one with no posts predicted past them.

**The fine fit.** Each post predicted in a still is matched to a blob of about its size,
with no other blob nearby (posts that run together in the most grazing views fail that
test and are left out). The camera's position, direction, and lens (four distortion
terms and a free center) are fitted to the matches, and the matching and fitting repeat
until the matches stop changing. Each match counts for less the more matches share its
part of the frame, so the frame's edges count as much as its middle, and the lens is held
to keep growing out to well past the frame's corners, so it can't fold back inside the
frame.

![Close-ups of the fitted outlines](images/fit-closeups.jpg)

*Close-ups of the same still as the first picture: posts near the camera at 2x (left)
and the back rows at 4x (right).*

### Is the fit good?

The fit reports how far, in pixels, each post's measured center lies from where the
model puts it, overall and by thirds of the frame. A set of posts near the grid's edge
is left out of a first fit and reported on its own, as a check on posts the fit didn't
see; the camera saved is then refitted with every post. On the printer fitted here:

| | Sightings | Median | 99% within | Worst |
|---|---|---|---|---|
| Posts in the fit | 5752 | 0.57 px | 3.6 px | 12 px |
| Posts left out of the first fit | 537 | 0.70 px | 3.3 px | 4.3 px |

A good fit has a median under 1 px everywhere, and the left-out posts close to the
others. The few large errors (14 of the 5752 are over 5 px) are near posts whose shaded
side the detector missed in part, and posts at the frame's edge that ran into a
neighbor. Look at the `--show` overlays too: the red outlines should sit on the posts at
every height.

Nothing above the nozzle's plane is measured (the frame's top third), so the model is
only extended there. Rendering what should be on the plate needs only the part below
the plane.

## Why not fit from a print?

`fit_camera.py` fits the model from a few stills of an ordinary print: the part's
outline at several layers, and the start G-code's prime line along the plate's front
edge. It needs no calibration print, and it draws that part well. But a part in the
middle of the frame, and one thin line along an edge, leave the camera's distance and
its focal length free to trade against each other: a camera farther away with a longer
lens draws the middle of the frame the same. On the printer here, that fit put the
camera about 40 mm too far from the plate, and drew the posts 35 px off at the median
and up to 200 px off near the camera.

![The fit from a print against the fit from the markers](images/print-fit-vs-marker-fit.jpg)

*The same still with the outlines from each fit: from a print (yellow, above) and from
the markers (red, below).*

Use `fit_camera.py` only when a calibration print isn't an option, and expect it to be
right only near where its part stood.

## The toolhead library

The toolhead and the gantry hide part of the frame, and where they are at the moment of
a still isn't reported. The toolhead grid (step 4) supplies a still of them at every
quarter inch of the printable area, and `toolhead.py` turns those into a library that
places the toolhead in any still and says which pixels it covers.

```
.venv/bin/python toolhead.py build ~/.local/share/3d-print-monitor/calibration/toolhead-<time>
.venv/bin/python toolhead.py locate still.jpg --save marked.png
```

`build` takes about 15 seconds. It needs the fitted camera (`--camera`, by default
`~/.config/3d-print-monitor/camera.json`) and writes the library to
`~/.local/share/3d-print-monitor/toolhead-library.npz`.

**What each grid point covers.** For each grid point, the library keeps a quarter-size
gray copy of the still and the pixels the toolhead and gantry cover there: where the
still differs from a background without them, the median of all the grid's stills
(at any one pixel, the toolhead is in only a few of them). The toolhead's dark lower
body barely differs from the chamber's dark back wall, so the camera's model adds it: its
shape, measured on the grid's stills with about 1 mm to spare, projected into the frame.
Where the bed and the print can show, that shape alone is the mask. The rest of the
toolhead and the gantry's rods are higher than the camera, so they can't hide anything
there, and whatever else changed between the stills is their shadow and reflections.

**Placing the toolhead.** `locate` compares a still with every still in the library, but
only over pixels where the bed and the print can never appear: those whose line of sight
misses the space the bed moves in, worked out from the camera's model. What's left is
the toolhead's upper body, the gantry, and the chamber's walls, so neither the bed's
height nor the print changes the match, and the comparison (a normalized correlation)
ignores the camera's changing exposure. The best match is the grid point nearest the
toolhead, give or take a step along the camera's line of sight, where moving the toolhead
barely changes its picture or the pixels it hides.

On the printer fitted here, three stills retaken at grid points after the blur sweeps
matched their own grid points (scores 0.997 to 0.999), and in all 43 stills of a 4.4 hour
print the toolhead was placed within 2.2 mm of the layer it was printing.

![A still marked with what the toolhead covers in magenta, and with its outline in yellow](images/toolhead-mask-and-outline.jpg)

*A still from the column print, marked two ways. Magenta: what the toolhead and gantry
cover at the grid point the still matched (X 127, Y 114.3). This is the mask for a
toolhead at rest (`--reach 0`), without the reach for blur described below. Yellow: the
toolhead's shape, drawn through the camera's model at the same grid point. The
[live page](live-page.md) draws this outline too, on the G-code's path.*

## The empty plate's library

The check for filament out of place learns what the empty plate looks like during the
print, and the toolhead and the gantry's rods shade much of it. Plate that was learned in
the shade looks like new filament when the light comes back. The stills from step 1 show
how bright the plate gets at each height, so the check can tell:

```
.venv/bin/python empty_plate.py ~/.local/share/3d-print-monitor/calibration/heights-<empty> \
    --type "Textured PEI Plate"
```

It needs the fitted camera and the toolhead library, takes a few seconds, and writes the
plate's file to `~/.local/share/3d-print-monitor/plates/`. `--type` is the plate's type as
the slicer names it in the G-code (the line `; curr_bed_type = ...`), and the checks use
the file that matches the job. For another type of plate, put it in and repeat step 1. No
posts and no new camera fit are needed.

The toolhead stays parked during step 1 and shades part of the plate, near the front left.
There, plate coming out of a shadow can still raise a false alarm.

## The blur test

```
.venv/bin/python toolhead.py blur ~/.local/share/3d-print-monitor/calibration/blur-<time>
```

The camera's frames each record about 0.15 s of motion, so a moving toolhead smears
along its path: about 19 mm at 100 mm/s, 38 mm at 250, and 70 mm at 500. The blur test
measures this on every frame of the sweeps (step 5). The toolhead spends as long at each
point of a steady move, so a smeared frame looks like the average of the library's
stills along the stretch the toolhead crossed during it; the stretch of the sweep's line
whose average best matches the frame gives the smear. The masks along that stretch show
what the smear covers.

| Speed | Frames | Placed off the line (median) | Within 10 mm | Smear (median, mid-move) | One still's mask covers (median, worst) |
|---|---|---|---|---|---|
| 100 mm/s | 176 | 2.3 mm | 98% | 19 mm | 94%, 74% |
| 250 mm/s | 159 | 2.7 mm | 88% | 38 mm | 86%, 57% |
| 500 mm/s | 167 | 2.7 mm | 78% | 70 mm | 84%, 51% |

The library places a smeared toolhead near the middle of its smear and close to the
sweep's line. The frames placed farthest off (up to 38 mm) are mostly from sweeps along
Y, where the whole gantry smears, roughly along the camera's line of sight. The match's
own mask misses part of a long smear, up to half of it at 500 mm/s, but the masks of all
the grid stills within 50 mm of the match cover at least 99.8% of it in every frame, at
every speed tested. So `locate --save` and the library's masks use that 50 mm reach by
default (`--reach` changes it). A blurred still can then be used as it is, which matters
because the toolhead is nearly always moving while it prints. The cost is a larger mask,
which covers more of the part under the toolhead and of the parts around it.

Two ways of limiting the reach give that back:

- **To the layer's outline,** in the comparison (`compare.py`): only grid points over the
  layer being printed count (around all its moves, with one grid step to spare), since
  straight travels between its parts stay inside that outline. If the match itself lies
  outside the outline, the toolhead is elsewhere (purging, parked, or between layers), and
  the whole reach counts. On the column print, the plain 50 mm reach would have left out
  up to 14.5% of the scored edges; limited to the layer, none. Where a layer's parts
  spread over much of the plate, the outline limits little.
- **To the nozzle's path,** in the checks on every still (`toolhead.PathMask`): the
  G-code's moves, laid out in time, give every stretch of path that the toolhead can cross
  during one frame. Only the stretches near the match whose library stills, averaged, look
  like the frame count. On the sweeps, these masks cover at least 99.9% of the smear in 19
  of 20 frames, and 89% in the worst. In a few frames (37 of 502) no stretch is near the
  match, and the outline's limit is used.

![A frame at 500 mm/s, and its mask](images/blur-500-masked.jpg)

*A frame from a sweep along Y at 500 mm/s: the toolhead and gantry are a streak across
the top. Magenta: the masks of the grid stills within 50 mm of the match. Cyan: the
outline of the match's own mask.*

## More

The traps met measuring this camera, and the geometry behind the rules the comparison
relies on, are in [knowledge/p1s-camera.md](knowledge/p1s-camera.md).

## Files

| File | What it is |
|---|---|
| `calibrate.py` | The calibration run: a marker model, and stills at known bed heights and toolhead positions. |
| `fit_markers.py` | Fits the camera's model from the calibration run's marker stills. |
| `fit_camera.py` | A quicker fit from stills of a print in progress, less exact away from the part. |
| `parked.py` | Where a sliding bed is in the printer's time-lapse pictures ([the A1](a1.md)). |
| `toolhead.py` | Places the toolhead in a still and masks what it covers, from the calibration's toolhead stills; the blur test. |
| `empty_plate.py` | The empty plate's library, from the calibration's stills of it (used by [the checks](checks.md)). |
| `cameras/p1s.json` | One P1S's fitted camera, a starting point for another. |
