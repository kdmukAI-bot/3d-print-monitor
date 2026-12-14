# The checks without AI

With `[checks]` on in the settings, the monitor compares every new still, one every
second or two, with the job's G-code, which it fetches from the printer. They need no AI,
and find a fallen part within seconds.

## The two checks

- **Is each part still standing?** Each object on the plate is drawn as it should look at
  the current layer, and scored by the share of its outline that the still shows. Only the
  outline that the toolhead isn't hiding counts. A part has failed when the median of its
  last eight scores is under 50%, after it once held 80%.
- **Is there filament where none should be?** The empty scene is learned from the stills,
  and anything that turns the filament's color and stays, away from where the parts should
  be, is out of place: strands, debris, a fallen part, or one that moved. It also has to
  be brighter than the empty plate gets at that height, so that plate coming out of the
  toolhead's shadow doesn't count.

## What happens then

The monitor runs the AI review on what they find at once, with one picture of the place
before, after, and marked. If the AI review sees nothing wrong, it only goes to the log.
If the AI review agrees, or can't be run, the alert goes out with that picture. A part
that is down then pauses the print at once. Anything else counts as one problem check,
with the AI review's next look within three minutes, so a harmless strand doesn't stop a
print by itself. With `--pause-after 0` nothing is paused. With `--no-ai`, what the checks
find goes out as they found it ([the monitor](monitor.md#without-the-ai-review)).

![An alert's picture: before, after, and marked](images/alert.jpg)

## Turning them on

They need the packages in `requirements.txt`, the fitted camera, and the toolhead library,
all made with your own printer (see [calibration.md](calibration.md)). Make a library of
each plate you use as well: the checks run without one, but shadows can then raise false
alarms. Set `enabled = true` under `[checks]`, run the service with the Python in `.venv`,
and make the AI review's routine looks rarer, with `--every 900`. On a Ryzen 5 5600X the
monitor then uses about a third of one core, and 1 GB of memory.

## Trying them on a recording

The monitor's `--record` keeps a print's stills. These then run the checks on them, and
draw the view at the top of the README or the alert's picture:

```
.venv/bin/python replay.py job.gcode.3mf RECORDING --camera camera.json
.venv/bin/python overlay.py job.gcode.3mf RECORDING --camera camera.json --at 112647 -o view.jpg
.venv/bin/python overlay.py job.gcode.3mf RECORDING --camera camera.json --at 112500 --alert \
    -o alert.jpg
```

## How well they work

They were tested on two recorded prints. The first is eight parts in white PETG, 500
layers, 3359 stills judged. A 5 mm pin fell over by itself at layer 82. Replayed through
the monitor, the checks flagged it 8 seconds after it fell, and with the AI review's
answer, Pause was pressed after 22. In the real print, with only the AI review looking
every three minutes, the first alert took 81 seconds and the pause over four minutes. The
other five reports were real too: loose filament building up on the cone, then a long
strand off the cylinder, and that strand falling to a new place later on. There were no
false alarms.

The second is a figure in gray PLA with tree supports, 602 layers, 15373 stills judged,
and nothing went wrong in it. The checks watched it live, without the empty plate's
stills, and raised one alert: plate coming out of the toolhead's shadow. Replayed without
those stills, the recording gives three false reports; with them, none. The first print's
six reports stay the same.

## Limits

- They were tested on those two prints only, both on the textured plate. Filament that
  isn't brighter than the plate needs a color test, which isn't written, so strands of it
  aren't found. The part check compares edges, not colors.
- Loose gray filament is often missed early in a print. In a test with strands and clumps
  painted into the gray print's stills, at places all over the plate, the check found 64
  of 68 white ones. Of the gray ones it found 34 of 40 from 19 mm of height on, but only 3
  of 28 below 10 mm.
- The empty plate's stills have to be of the type of plate in the printer. The checks go
  by the type that the job was sliced for.
- A part that shifted is found from about 2 mm near the camera and 3 mm at the far side.
- The first 10 layers aren't judged, nor is the rest of a layer in which the print was
  paused. Nor are stills taken during a filament change or the print's end, while the
  printer has lowered the bed and the toolhead is away at the cutter or the purge chute.
- In a print sliced by object, only the outline from 1 mm below the nozzle down counts,
  so while the next object is low, little or none of a finished one is judged.
- A part that stops growing (a clog) shows slowly: half of its outline, down to 60 mm
  below the nozzle, has to be missing first.
- Parts are told apart by the object labels in the slicer's G-code. Without them, the
  plate is judged as one part.

How they work inside, and the traps found building them:
[knowledge/finding-failures-without-ai.md](knowledge/finding-failures-without-ai.md).

## Files

| File | What it is |
|---|---|
| `live_checks.py` | Runs the checks on every still of the print in progress, for the monitor. |
| `checks.py` | The checks on one still after another, and when a still can't be judged. |
| `part_check.py` | Is each part still standing? |
| `out_of_place.py` | Is there filament where none should be? |
| `empty_plate.py` | How bright the empty plate can look at each bed height, from the calibration's stills of it. |
| `replay.py` | Runs the checks on a recorded print. |
| `overlay.py` | Draws what the checks see: the view at the top of the README, and the alert's picture. |
