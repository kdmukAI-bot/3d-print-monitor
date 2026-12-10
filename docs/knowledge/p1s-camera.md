# The P1S chamber camera as a measuring instrument

What it takes to draw, from the Bambu Lab P1S's own chamber camera, where the G-code says
the plastic should be, and the traps met fitting the camera's model.

## The frame that stays still

The P1S's toolhead moves only in X and Y; the bed drops one layer height per layer. So
the plane of the nozzle's tip, where each layer is laid, is fixed in the camera's frame,
and the part printed so far hangs just under it. In the code's coordinates (`camera.py`),
X and Y are the G-code's, and Z is measured from the nozzle's plane: a point the G-code
laid at height z, seen while the nozzle is at height z_nozzle, is at Z = z - z_nozzle.
One camera model then serves every layer of every print.

The still is 1280 x 720, through a fisheye lens with visible barrel distortion near the
frame's edges. `camera.py` uses the Kannala-Brandt model, the one OpenCV's fisheye module
uses.

## Where the camera is

The camera is in the chamber's left wall, near the front, just in front of the light bar
and about level with the gantry's underside. One P1S's fit from printed markers
(`cameras/p1s.json`) put it about 31 mm left of the printable area's left edge (X -31),
34 mm behind its front edge (Y 34), and 21 mm above the nozzle's plane, turned 60
degrees from straight back toward the right and tilted 10 degrees down, with about
844 px per radian at the frame's middle. The lens's center is about 26 px right of the
frame's middle and 22 px above it, and the frame's farthest corner is about 58 degrees
off its axis. The posts of a full-plate grid nearest the camera are only about 50 mm
from the lens.

Seen from there, the plate's far corner near the middle of the frame is its back right
one. The back edge runs from that corner to the frame's left side, and the right edge to
the frame's right side, where the prime line comes down toward the camera. The plate is
a little larger than the 256 mm printable area, and its front edge has a tab, so its
edges aren't at known G-code coordinates.

## Trap: a round part can't tell which side the camera is on

Fitting the camera to a round part (a cylinder on a round foot) found two solutions that
fit equally well, to half a pixel: one at the front right turned left, and its mirror
image at the front left turned right. A solid of revolution has the same outline from
both. Something not symmetric has to decide: the prime line the start G-code lays along
the plate's front edge (X 18 to 240 at Y 1 to 1.5, with a 10 mm leg back at X 240), a
part that isn't round, or knowing where the camera is mounted. Both mirrored solutions
were wrong anyway, for the next reason.

## Trap: a part and the prime line don't fix the focal length

The part covers only the middle of the frame. Near the middle, a camera farther away with
a longer focal length draws the part the same as a nearer one with a shorter focal
length. A part-only fit settled about 180 mm from the part with 800 px per radian, near
the front, matching every outline to half a pixel while putting the prime line tens of
pixels off. Adding the prime line moved the camera to the left wall and put the line
within 1 to 3 px, which looked settled but wasn't: that fit had the camera about 40 mm
too far left, with 980 px per radian against the true 844, and drew printed markers
35 px off at the median and up to 200 px off near the camera. A thin line along one
edge, plus a part in the middle, still leaves the distance and the focal length free to
trade. Known points spread over the whole frame, and over a range of depths, are what
pin them.

## Trap: the plate's edges can't rescue a lens fitted near the middle

Adding the plate's edges, found in the same stills, doesn't fix the corners. With the
plate held to cover the printable area, a two-term lens (even with its center free)
still misses the left and back edges by 10 to 30 px; the left edge, which really runs
steeply down to the frame's bottom, comes out as a shallow curve across the plate. A
search for an edge near where the model puts it also misses most of an edge the model
has wrong. And the plate's speckle is no guide to where it ends: the texture fades with
distance and light, so a texture test "finds" the edge in the middle of the plate. The
corners need known points of their own: markers, or the toolhead at known positions,
spread across the whole frame.

## Rule: keep the lens's polynomial growing

The Kannala-Brandt radius is a polynomial in the angle off the axis, and a fit with
little data toward the corners can bend it over: one two-term fit stopped growing about
51 degrees off the axis, right at the frame's corners. Past that angle the model folds
back, and points well outside the view project into the frame. So the marker fit holds
the radius's slope above a quarter of the focal length out to 69 degrees, well past the
corners, and `camera.py` treats any point past the angle where the radius stops growing
as out of view (depth at or below zero, which the renderer already skips).

One landmark does work: a white strip on the bed's right side moves with the bed, and
the plate's right edge shows as a crisp line against it (and against the white air
filter box behind the plate, once the bed is low enough).

## Fitting to printed markers

White posts (8 mm across, 5 mm tall) on a 24 mm grid out to the printable area's
corners, seen with the bed stepped 2 mm at a time from 8 to 200 mm below the nozzle,
give points at known places over the whole lower two thirds of the frame. Each post is
a blob; its centroid is compared with the centroid of the post's silhouette as the
model draws it (the outline around its projected top and bottom circles), not with the
projection of the post's center, which sits a little off the silhouette's centroid.

### Trap: the camera's exposure changes with what's in view

The camera adjusts its exposure: with the white posts filling the frame, the rest of the
scene comes out about 25% darker than the same scene with an empty plate. As the empty bed
goes from 8 to 250 mm below the nozzle, the chamber's walls come out 2.5 times as bright.
Comparing two stills needs one scaled to match the other first, from a part of the frame
that is the same in both (the chamber's walls above the plate).

The toolhead changes the light on every pixel up there a little, so none stays the same on
its own. The median ratio over the wall's pixels that the toolhead hides in neither still
is steady: in four stretches of a print it moved by 0.01 at most.

### Trap: a post's shaded side is darker than the plate

Near the camera, the side of a white post away from the light bar is gray, darker than
the gold plate around it, so a brightness threshold cuts the post in half. What sets a
post apart there is texture: the plate is speckled and a post's face is smooth (a local
spread of 1 to 11 gray levels in a 7 px window, against 12 to 52 on the plate). Farther
back the plate's speckle fades, and there a post is simply much brighter than the empty
plate at the same height. A pixel that is smooth where the empty plate is speckled, or
clearly brighter than the empty plate, is post.

Shadows pass the texture test too (a shadow on the plate is a smooth patch), but a
shadow's blob is darker on average than any post's, and mostly separate from it: the thin
bright rim around a post fails the texture test and splits them. Dropping dark blobs, and
blobs cut by the frame's edge, leaves the posts.

A smooth black plate should avoid this trap and the glare below, since a white post's
shaded side is still lighter than black, though a glossy plate may mirror the posts.
Neither has been tried.

### Trap: a grid of identical posts matches shifted by a post

The grid is periodic, and moving the camera by one grid step reproduces the same picture
with every post's label shifted by one. A fit from a start that is tens of millimeters off
can settle into such a shifted match, or into a wrong match in between, and still look
close. Two things find the true one: starting from many cameras around the given one with
a plain fisheye lens (with distortion terms free, a wrong match can bend the lens to fit
part of the frame), and then trying the best few moved by whole grid steps. Only the
grid's edges, and the empty front-left corner, tell the shifted matches apart, and the
true match is the one with no posts predicted past them.

## Trap: glare on the textured plate passes for white plastic

The gold textured plate glints, and its glare is bright and nearly gray, so a brightness
and saturation test takes it for white filament. Under the chamber's lights, white PETG
leans blue (blue minus red about +15 to +37 of 255) and the glare leans red (about -24),
which separates them. Color tests stay fragile, though: dark filaments and changing light
defeat them, which is why the comparison (`compare.py`) matches outline edges and not
colors. The camera fit still segments light plastic, so fit from a white or pale print.

## Rule: what the toolhead can hide

The toolhead never reaches below the nozzle's plane, and the camera sits only about 21 mm
above that plane. A line of sight to a point Z mm below the plane rises above the plane
only in the stretch nearest the camera: the first 21 / (21 + |Z|) of the way from it.
For the toolhead, which reaches about 40 mm from the nozzle, to block that line to the
part it is printing, about 185 mm from the camera, the point must be within about 6 mm
of the plane. So while the toolhead is over the part, outline more than 8 mm below the
nozzle's plane is in plain view, and the comparison scores only that. A toolhead that
travels between the camera and the part can still hide deeper outline.

## Rule: where to crop

Over the whole printable area, the nozzle's plane is never higher in the frame than row
235, and 20 mm above it never higher than row 188. Cropping the top 175 rows keeps the
nozzle and the 20 mm above it in view anywhere over the printable area, and drops the
gantry and the toolhead's upper body. (The markers measure the model only from the
nozzle's plane down; above it, the model is extended, not measured.)

## Finding the toolhead

### Rule: match only where the bed can never appear

A still is placed against the toolhead grid's stills by comparing only pixels whose line
of sight misses the box the bed moves in (from the camera's model): the toolhead's upper
body, the gantry, and the walls. The bed's height and the print then can't sway the
match, and a normalized correlation absorbs the camera's exposure changes. Even with the
part under the toolhead, a print's stills score 0.88 to 0.95 against the grid, and the
grid's own stills retaken score 0.997 to 0.999.

### Trap: a match can't be refined between grid points

Moving the toolhead along the camera's line of sight barely changes its picture, so the
correlation's peak over the grid is a ridge along that line, not a point, and a surface
fitted to the peak can't place the toolhead between grid points. Leave a grid still out
and its best match is a neighbor almost exactly along the line of sight, up to about
two steps away. It doesn't matter for masking: where the picture barely changes, neither
do the pixels the toolhead hides, so the nearest grid still's mask serves.

### Trap: the toolhead's lower body vanishes against the back wall

With the bed at its lowest, the toolhead's dark lower body sits in front of the chamber's
dark back wall and differs from it by less than any useful threshold, so a mask made from
the difference with an empty background leaves out the part nearest the print. The
camera's model places it instead: the body's shape around the nozzle, projected. In the
eight grid stills checked, spread over the plate, the nozzle's projection lands at the
bottom of the toolhead: a check of the model at the top of the range the markers measured.

Measure the shape rather than boxing it in. A box 60 mm square and 30 mm tall around the
nozzle covers the body at every grid point, but the real underside is beveled, and 4 to
11 mm above the nozzle's tip at its edges. With the box, the masks hid the top of every
part near the toolhead.

### Trap: the toolhead's shadow looks like the toolhead

The difference with an empty background also marks the toolhead's shadow and its
reflections on the plate and the walls, well below the toolhead. Nothing above the
camera's own height can hide anything below the nozzle's plane, so wherever the bed or the
print can show, use the projected lower body alone as the mask.

### Rule: a frame spans about 0.15 s, so mask the whole smear

Frames record about 0.15 s of motion (whether by a long exposure or by blending frames,
the camera doesn't say): the toolhead smears about 19 mm at 100 mm/s, 38 mm at 250, and
70 mm at 500. A smeared frame matches the average of the grid's stills along the
stretch the toolhead crossed, which measures the smear. The best single match lands
near the smear's middle, so the masks of all grid stills within 50 mm of it cover at
least 99.8% of a smear at up to 500 mm/s, whichever way the toolhead was moving. No
still needs retaking for blur, which matters because nearly every still taken during a
print is blurred.

The reach has a price: it includes toolhead positions 50 mm nearer the camera, whose masks
cover the top of the part being printed and the parts around it.

### Rule: limit the mask to where the G-code puts the toolhead

While a layer prints, the nozzle stays over the layer's outline (straight travels between
its parts included), so only grid points within 50 mm of the match and over that outline
need to count. A match outside the outline means the toolhead is elsewhere, and the whole
reach counts. That is enough for one part. Where a layer's parts spread over the plate,
the outline limits little.

The path in time limits it further. The G-code's speeds, accelerations, and corners give
the nozzle's place at every moment of a layer, and so every stretch of path that one frame
can span. Keep the stretches that pass within two grid steps of the match and whose
averaged grid stills look like the frame. On a plate of eight parts, this and the measured
shape left about seven parts in the open in an average frame, instead of three.

Use the layers on either side too, since the layer that the printer reports can be a
couple of seconds behind.

The slicer's speed settings are no guide to the reach. The column's job set walls at
200 to 300 mm/s, but the small post's layers printed at 28 mm/s, slowed for cooling,
while travels ran at 500 mm/s and took under 1% of the time.

The motion in a sweep also aliases with the frame rate: a 244 mm pass at 500 mm/s and
back takes about 1.08 s against a frame about every second, so successive frames creep
along the motion's cycle, and several can catch the toolhead turning around. Judge
smear only from frames placed well away from a sweep's ends.

## Lighting

The chamber's main light is a bar along the left wall, just behind the camera and about
level with it, with strips under the ceiling's four edges shining down. A render lit from
the camera, or from the front, shades the part's flared base differently from the still;
`render_layer.py` lights from the left wall, about 20 degrees above level, and from
above. Shading stays approximate (each extruded line's sides are drawn as vertical
faces), which is one more reason to compare outlines rather than images.

## Driving the printer for calibration

The P1S takes single G-code lines over its local MQTT connection (the `gcode_line`
command), and carries them out while idle after a print, with no re-homing needed. With
current firmware this needs Developer Mode. `calibrate.py` uses it to step the bed and the
toolhead and take a still after each move.

The camera's port (6000) serves two connections at once, each with a still about every
1.3 s. A third isn't refused: it gets no answer until it times out, which looks like a
network fault. A slicer's live view counts as one, and so does Home Assistant's Bambu Lab
integration, which keeps its connection open all day.

The printable area is not the toolhead's reach. In the front-left corner the slicer
excludes from printing (X 0 to 18, Y 0 to 28), the toolhead's front cover hits the
frame: a grid that went there knocked it off. The stock G-code never goes further left
than X 20 at the front (the cutter push at X 20, Y -3) or X 18 (the load line at Y 1).
So `calibrate.py` refuses any move that ends in, or passes through, X below 20 with Y
below 30; the toolhead phases start with a move to the plate's center, which is clear of
that corner from anywhere outside it, and turn the grid's rows along Y before X there.

The collision also cost the motors steps: afterward, the toolhead sent to the plate's
center stopped about 30 px (several mm) from where it stops once re-homed. Stills taken
after a knock are not at their commanded positions; re-home and retake them.

After a restart the printer knows neither X, Y, nor Z. Bambu's own start G-code homes X
and Y with `G28 X` (the toolhead goes to its home at the back right) and moves in X and
Y before it homes Z, so the same works for calibration. Homing Z touches the nozzle to
the plate, so with markers on the plate leave Z alone: `calibrate.py --bed-low` keeps
the bed where it is (it must already be at its lowest) and sends no Z move. After a
fresh `G28 X`, the toolhead at the end G-code's park (X 100, Y 265) matched the still
taken there before the collision to the pixel.

The camera serves about one new frame a second (sometimes two seconds apart), and a
move shows in the frames 2 to 3 s after it's sent: the frame a second after sending
never shows it yet, and the one at 2 s sometimes shows it halfway. A fixed short wait
therefore risks keeping two stale frames that agree with each other. Waiting for a frame
that differs from the last still, then for two fresh frames that agree, works: compared
by the 99th percentile of their gray-level difference at 320 x 180, two frames of a still
scene differ by about 4, and a quarter-inch toolhead step or a 2 mm bed step (with the
plate in view) by 20 to 90. Each still then takes about 5 s.

With the bed at its lowest (Z 250), the plate is out of the frame entirely; the view is
the chamber's floor and back wall. On an empty plate, 2 mm bed steps stop registering
from about Z 170 down (all but a few of the steps from 170 to 250 looked like noise),
so the script logs such a still as not moved and keeps it after a timeout; a still
from that stretch is a background, not a measurement.
