# Finding failures without AI

Traps and rules from checking camera frames against the G-code: whether each part still
stands, and whether there is filament where none should be. The camera model and the
toolhead masks they rest on are in [p1s-camera.md](p1s-camera.md).

## Is each part still there?

### Rule: score parts one at a time, on their open outline only

One score for the whole plate barely moves when a thin part falls. Scored alone, a fallen
5 mm pin went from 100% of its outline to 6% in one frame. Count only the outline that the
toolhead isn't hiding, and call a failure on the median of several views (eight here),
never on one frame.

An edge found under the toolhead's mask proves nothing. Outlines moved to bare plate are
"found" there too, from the toolhead's own edges.

### Trap: the status says "running" while the bed is somewhere else

The expected picture assumes the bed is at the layer's height. It isn't after a pause,
while the nozzle heats again, or after the last layer, while the bed drops. Both gave
false failures of parts that were standing. Judge only while the stage is "printing", and
after a pause wait for the next layer to start.

The stage isn't enough on its own. During a filament change the printer lowers the bed
until the nozzle is 3 mm above the tallest layer so far (2.6 mm lower than while printing,
in the prints measured) and sends the toolhead to the cutter and the purge chute, for a minute or more,
and the stage stays "printing" throughout. The change's moves are in the G-code, between
`M620 S<n>A` and `M621 S<n>A`, so skip a still while the toolhead is on them or away from
the layer's other moves. The same holds for the end routine after the last layer's
plastic, which the G-code doesn't mark that way.

A print sliced by object moves the bed the other way: after one object's last layer, the
next layer is the next object's first, near the plate again. Placing the nozzle at the
finished layer's height is then off by the whole first object's height for that layer.
Use the next layer's height when it is lower.

### Rule: leave skipped objects out of everything

A skipped object is no longer expected in the picture, and its moves no longer take time.
Leaving them in the path's timing doubled how often the layer's progress jumped by over a
second.

## Is there filament where none should be?

Learn what the empty scene looks like, pixel by pixel, wherever neither a part nor the
toolhead is in the way. Then look for pixels that moved most of the way to the filament's
color and stayed there.

### Trap: a textured plate glitters

Under the chamber light, specks of the plate are as bright as white filament, and they
change as the bed drops. Brightness alone flagged thousands of pixels on a healthy print.
Two things fix it: use the mix of color channels that best separates the filament from the
scene's own changes (a linear discriminant, from the frames themselves), and compare each
change with the usual change at that spot.

### Trap: what is on the bed moves in the picture

The plate's rim and the purge line shift by 1 to 3 pixels per 0.2 mm layer, most at the
start of a print, so they look new. Move what was learned about the plate down with it,
through the camera model, at every layer.

### Trap: plate coming out of a shadow looks like new filament

The toolhead and the gantry's rods shade much of the plate, and which parts depends on
where the toolhead works. A patch that stays in the shade for half a minute is learned
that way. When the light comes back, it turns brighter, grayer, and stays so: at one spot
on the textured plate, from 85 of 255 to 150 at the same bed height. Gray or white
filament does the same.

Neither the bed's height nor the toolhead's place alone says how bright the plate should
be. What works is a limit: filament has to be brighter than the empty plate gets in full
light at that height, from stills of it at many heights. Shadows only make the plate
darker than that, so they can't raise an alarm. Where the toolhead shaded the plate in
those stills too, the limit is too low.


If the empty scene and its usual change keep learning from a new strand, the limit rises
past the strand before it has lasted long enough to count. Thin strands and small shifts
vanish this way while large objects still show. Limit how much one frame can teach, and
stop learning around anything already flagged.

Freezing every suspicious pixel instead is worse: glitter then freezes itself and stays
flagged.

### Limits

- A part that shifted by 1 mm isn't found; 2 mm is near the camera, 3 mm at the far side.
- Filament in front of a part of the same color can't be told from it, so a fallen part is
  outlined only where it leaves the other part's silhouette.
- Filament no brighter than the plate needs a color test in place of the brightness one.
  A darkness test can't stand in for it: shadows darken the plate just as dark filament
  does, and the empty plate's stills say how bright it gets, not how dark.

## Showing it

- A fixed overlay color always clashes with some filament. Leaving the parts as they are
  and darkening everything else works for most colors; for dark filament, lighten it
  instead. The sliced 3MF's `Metadata/slice_info.config` gives each filament's color and
  weight.
- Outline a problem in white and then red. The white keeps the red visible on red parts.
- The printhead drawn from the G-code's timing can trail the real one. On the gray figure
  print, it was 10 pixels or more from the toolhead library's best match in about a third
  of the stills. For a time-lapse of one still per layer, pick a still of each layer
  where the two agree.
- The camera sits above the nozzle's plane, so where the toolhead and a part overlap in
  the picture, the toolhead is always in front.
- An outline draws the eye but hides the context. An alert needs the untouched picture
  too, and one from before.
