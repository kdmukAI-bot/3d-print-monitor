# 3d-print-monitor

![A thin pin falls over in a recorded print, and the checks flag it](docs/images/splash.webp)

*A recorded print of eight parts, replayed through the checks without AI. A thin pin falls
over and sticks to the cone, and 8 seconds later it is flagged. Green: parts where the
G-code puts them. Red: where the pin should be, and filament where none should be. Yellow:
the printhead. Drawn by `overlay.py`.*

Failure detection for a Bambu Lab P1S. It connects to the printer over your own network,
with the printer's access code:

- **The monitor** (`monitor.py`) follows every print. It sends a Telegram alert, with
  a picture, when the printer reports an error or when a print is failing, and can pause
  the print. On its own, it asks Claude to judge a still every few minutes.
- **The checks without AI** (`checks.py`, optional) compare every still, one every second
  or two, with the job's G-code: is each part still standing, and is there filament where
  none should be? The monitor then asks Claude about what they find, and only now and then
  otherwise. They need your printer's camera calibrated.
- **The renderer and the comparison** (`render_layer.py`, `compare.py`) draw the print as
  its G-code says it should look at any layer, from the camera's viewpoint, and score how
  well a still matches.

It was built and tested on one P1S, with its 1280 x 720 chamber camera. The X1 series
shares the layout (a bed that drops, a toolhead that moves only in X and Y), but its
camera sends video in a way that `printer.py` can't read.

The direct connection is new. The state, the camera's stills, and the job's file have been
read from the P1S, but the Pause command has so far been tested only with a stand-in
printer (`tests/stand_in.py`) replaying a recorded print.

| File | What it is |
|---|---|
| `monitor.py` | The monitor. Standard library only (Pillow for `crop_top` and for timing the last still), unless the checks are on. |
| `3d-print-monitor.service` | A systemd user unit for the monitor. |
| `config.example.toml` | The settings file, to copy to `~/.config/3d-print-monitor/config.toml`. |
| `printer.py` | The connection to the printer: its state, the camera's stills, the job's file, and Pause. Standard library only. |
| `certs/bambu-ca.pem` | Bambu Lab's public certificate authorities, to tell that it is a Bambu printer that answers. |
| `live_checks.py` | Runs the checks without AI on every still of the print in progress, for the monitor. |
| `checks.py` | The checks on one still after another, and when a still can't be judged. |
| `part_check.py` | Is each part still standing? |
| `out_of_place.py` | Is there filament where none should be? |
| `empty_plate.py` | How bright the empty plate can look at each bed height, from the calibration's stills of it. |
| `replay.py` | Runs the checks on a recorded print. |
| `overlay.py` | Draws what the checks see: the picture above, and the alert's picture. |
| `job.py` | A print job part by part: the pixels and the outline each should have at a layer. |
| `toolpath.py` | Reads the printer's G-code (`.gcode` or `.gcode.3mf`) into extrusion segments. |
| `moves.py` | The nozzle's path in time, from the G-code's speeds and accelerations. |
| `progress.py` | How far into its layer the printer is, from the toolhead's places in the last stills. |
| `camera.py` | The camera's model: position, direction, and a fisheye lens. |
| `fit_markers.py` | Fits the camera's model from the calibration run's marker stills. |
| `fit_camera.py` | A quicker fit from stills of a print in progress, less exact away from the part. |
| `render_layer.py` | Renders the print at a layer from the camera's viewpoint, beside the still. |
| `compare.py` | Scores a still against the render by its outline edges. |
| `render_now.py` | The above for the print in progress. |
| `calibrate.py` | The calibration run: a marker model, and stills at known bed heights and toolhead positions. |
| `toolhead.py` | Places the toolhead in a still and masks what it covers, from the calibration's toolhead stills; the blur test. |
| `cameras/p1s.json` | One P1S's fitted camera, a starting point for another. |
| `docs/calibration.md` | Calibrating the camera: the calibration run, the fit, the toolhead library, and the blur test. |
| `docs/knowledge/` | Notes on the P1S camera's geometry, the traps found fitting it, and finding failures without AI. |
| `tests/` | Tests of the checks on a made-up print, and of the connection with a stand-in printer (which needs the `openssl` command): `.venv/bin/python -m unittest discover tests`. |

## Setup

- **The printer,** on the same network. You need its IP address (best reserved in your
  router, so that it doesn't change), its serial number, and its access code. The last is
  on the printer's screen, under the network settings; save it in a file only you can
  read.
- **Developer Mode,** for pausing a print and for the calibration run. Recent firmware
  refuses commands that aren't signed by Bambu's own software unless this is on, and it is
  offered only in LAN Only Mode, which cuts the printer off from Bambu's cloud and the
  Bambu Handy app. Without it, the alerts still come, and the message at the start of each
  print says that it can't pause.
- **A Telegram bot** (from BotFather) and the chat ID it should write to, each in a file.
- **The Claude Code CLI** (`claude`), logged in on a Claude plan; the monitor runs
  `claude -p` for each check.
- Python 3.11 or later. The monitor alone needs nothing more; everything else needs numpy,
  Pillow, and SciPy:

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
mkdir -p ~/.config/3d-print-monitor && cp config.example.toml ~/.config/3d-print-monitor/config.toml
```

Then fill in `config.toml`: the printer's address and serial number, the access code's
file, and the Telegram files.

**The P1S's camera serves two programs at once.** The monitor needs one of the two places
while a print runs, so the slicer's live view can be open beside it. If two other programs
have the camera, the monitor gets no stills, and says so. One that keeps it open all day,
as Home Assistant's Bambu Lab integration does, is best turned off there (its "Camera"
switch).

## The monitor

It stays connected to the printer, which reports its state as it changes. While a print
runs, it takes a still every few minutes and asks Claude whether the part is still
standing and printing cleanly. Each check sends the still, the last still judged ok, the
slicer's preview of the plate (from the job's file, which it fetches from the printer),
and the current layer.

It writes to Telegram only when something needs attention: a problem (the first two checks
in a row, then every fifth), a printer or HMS error, three unclear stills in a row past
the first layers, two checks with no fresh still, five minutes without a connection to the
printer during a print, three checks with no answer from Claude, or a Pause that the
printer didn't follow. It also sends one message, with a still, when it starts watching a
print and one when the print ends. The last still is taken once the toolhead has parked
and before the bed drops, while the print is still in view. Routine checks go only to its
log.

After a pause, whoever pressed it, the count of failed checks starts again. Claude is told
that a person resumed the print, and which objects were skipped, so it doesn't report what
that person has already seen.

Run it as a user service, so it waits for each print, watches it, and waits for the
next. Edit the paths in `3d-print-monitor.service` first:

```
cp 3d-print-monitor.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now 3d-print-monitor
loginctl enable-linger "$USER"   # start at boot without a login
```

Options, on the service's command line:

- `--every`: seconds between Claude's checks (default 180). With the checks without AI
  on, 900 is enough; if they stop working, the monitor goes back to 180.
- `--model`: the Claude model (default `sonnet`).
- `--pause-after`: problem checks in a row before it pauses the print (default 2; 0 for
  never).
- `--part`: what is printing, in words, added to the plate preview. For an unusual part,
  say which way intended features (pockets, holes, overhangs) face, so they aren't taken
  for damage.
- `--record FOLDER`: with the checks without AI on, keep every still of each print, for
  `replay.py` and `overlay.py`: about 170 MB per hour of printing.
- `--once`: one check of the current still, printed, with no alerts.

The log is `~/.cache/3d-print-monitor/monitor.log`, beside the stills: the last 40 judged
ok and every one judged a problem.

`crop_top` in the settings cuts the gantry and the toolhead's upper body off each still
before Claude sees it. On the P1S fitted here, the nozzle's plane is never higher in the
frame than row 235, and 20 mm above it never higher than row 188, so 175 keeps the nozzle
and the 20 mm above it in view anywhere over the printable area.

### Choices

- **Claude Sonnet,** because the judgment is visual and the scene is busy: a fixed
  wide-angle camera, a bed that sinks as the part grows, a toolhead that hides part of
  the frame, glue marks on the plate. Haiku is cheaper but more likely to miss a tangle
  of strands or raise false alarms. A check takes about 6 seconds.
- **`claude -p` on a plan, not the API.** The images go in as base64 blocks in one
  `--input-format stream-json` message, so Claude needs no tools (`--tools ""`), and
  `--system-prompt` replaces Claude Code's own prompt. `--bare` would skip more start-up
  but accepts only an API key.
- **A still every 3 minutes.** For a tall, thin part printing at about 12 seconds a
  layer, that is about 3 mm of height: if the part falls, little plastic goes into the
  air before the next check.
- **Straight to the printer,** with nothing in between to install: the printer gives its
  state, the camera's stills, and the job's file over the local network, and takes the
  Pause command there. The access code goes only to a device whose certificate is signed
  by Bambu Lab and made out to your printer's serial number.

## The checks without AI

With `[checks]` on in the settings, the monitor compares every new still with the job's
G-code, which it fetches from the printer:

- **Is each part still standing?** Each object on the plate is drawn as it should look at
  the current layer, and scored by the share of its outline that the still shows. Only the
  outline that the toolhead isn't hiding counts. A part has failed when the median of its
  last eight scores is under 50%, after it once held 80%.
- **Is there filament where none should be?** The empty scene is learned from the stills,
  and anything that turns the filament's color and stays, away from where the parts should
  be, is out of place: strands, debris, a fallen part, or one that moved. It also has to
  be brighter than the empty plate gets at that height, so that plate coming out of the
  toolhead's shadow doesn't count.

**What happens then.** The monitor asks Claude about it at once, with one picture of the
place before, after, and marked. If Claude sees nothing wrong, it only goes to the log. If
Claude agrees, or can't be reached, the alert goes out with that picture. A part that is
down then pauses the print at once. Anything else counts as one failed check, with
Claude's next look within three minutes, so a harmless strand doesn't stop a print by
itself. With `--pause-after 0` nothing is paused.

![An alert's picture: before, after, and marked](docs/images/alert.jpg)

**Turning them on.** They need the packages in `requirements.txt`, the fitted camera, and
the toolhead library, all made with your own printer (see
[docs/calibration.md](docs/calibration.md)). Make a library of each plate you use as well:
the checks run without one, but shadows can then raise false alarms. Set `enabled = true`
under `[checks]`, run the service with the Python in `.venv`, and make Claude's routine
checks rarer, with `--every 900`. On a Ryzen 5 5600X the monitor then uses about a third
of one core, and 1 GB of memory.

**Trying them on a recording.** `--record` keeps a print's stills. These then run the
checks on them, and draw the view at the top of this page or the alert's picture:

```
.venv/bin/python replay.py job.gcode.3mf RECORDING --camera camera.json
.venv/bin/python overlay.py job.gcode.3mf RECORDING --camera camera.json --at 112647 -o view.jpg
.venv/bin/python overlay.py job.gcode.3mf RECORDING --camera camera.json --at 112500 --alert \
    -o alert.jpg
```

**How well they work.** They were tested on two recorded prints. The first is eight parts
in white PETG, 500 layers, 3359 stills judged. A 5 mm pin fell over by itself at layer 82.
Replayed through the monitor, the checks flagged it 8 seconds after it fell, and with
Claude's answer, Pause was pressed after 22. In the real print, with only Claude looking
every three minutes, the first alert took 81 seconds and the pause over four minutes. The
other five reports were real too: loose filament building up on the cone, then a long
strand off the cylinder, and that strand falling to a new place later on. There were no
false alarms.

The second is a figure in gray PLA with tree supports, 602 layers, 15373 stills judged,
and nothing went wrong in it. The checks watched it live, without the empty plate's
stills, and raised one alert: plate coming out of the toolhead's shadow. Replayed without
those stills, the recording gives three false reports; with them, none. The first print's
six reports stay the same.

### Limits of the checks

- They were tested on those two prints only, both on the textured plate. Filament that
  isn't brighter than the plate needs a color test, which isn't written, so strands of it
  aren't found. The part check compares edges, not colors.
- Loose gray filament is often missed early in a print. In a test with strands and clumps
  painted into the gray print's stills, at places all over the plate, the check found 64 of
  68 white ones. Of the gray ones it found 34 of 40 from 19 mm of height on, but only 3 of
  28 below 10 mm.
- The empty plate's stills have to be of the type of plate in the printer. The checks go by
  the type that the job was sliced for.
- A part that shifted is found from about 2 mm near the camera and 3 mm at the far side.
- The first 10 layers aren't judged, nor is the rest of a layer in which the print was
  paused.
- A part that stops growing (a clog) shows slowly: half of its outline, down to 60 mm
  below the nozzle, has to be missing first.
- Parts are told apart by the object labels in the slicer's G-code. Without them, the
  plate is judged as one part.

## Rendering what should be there

The G-code says exactly where the plastic should be, and on the P1S the bed drops one
layer height per layer while the toolhead moves only in X and Y. So the layer being
printed always lies in the nozzle's plane, fixed in the camera's frame, and the part
printed so far sits just under it. With the camera's position, direction, and lens
known, the part can be drawn as it should look at any layer and compared with the still.

**The G-code.** The printer keeps each job's file, and `render_now.py` fetches it from
there. Any `.gcode` or `.gcode.3mf` from Bambu Studio or OrcaSlicer works too, arcs
included.

**The camera.** `cameras/p1s.json` is one P1S's fit, and enough to try the renderer and
the comparison. Mounts and lenses vary, so fit your own (and refit if the camera is
bumped); see [docs/calibration.md](docs/calibration.md). The same calibration makes the
toolhead library, which the checks need and the comparison can do without. None is
included, because it only fits the camera it was made with: with stills shifted as if that
camera pointed one degree higher or lower, the toolhead was placed more than 25 mm off in
about a quarter of them.

**Render and compare:**

```
.venv/bin/python render_now.py -o now.png       # the print in progress
.venv/bin/python render_layer.py job.gcode.3mf --camera camera.json --layer 243 \
    --still still.jpg -o out.png                # any still; --color feature for slicer colors
.venv/bin/python compare.py job.gcode.3mf --camera camera.json --still still.jpg:243 \
    --save marked.png                           # edges: green seen, red missing, blue hidden
```

The comparison scores the share of the render's outline edges that the still shows at
the same place, facing the same way. The toolhead never reaches below the nozzle's plane,
and the camera sits only about 20 mm above that plane, so while the toolhead is over the
part it can hide only the outline within a few millimeters of the plane. Edges closer
than `--clear` mm (default 8) are left out.

The toolhead can also stand between the camera and the part: printing the near side of
a wide part, or another part nearer the camera. With the toolhead library built from
the calibration run (see [docs/calibration.md](docs/calibration.md)), the comparison finds
the toolhead in the still and leaves out the edges it may cover, its motion blur
included (`--no-toolhead` turns this off).

Edges more than `--depth` mm below the plane (default 50) are left out too: a part that
falls or shifts shows near the top anyway.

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

![Layer 430 of the column print: the still, and the render over it](docs/images/column-render-layer430.jpg)

### Limits

- The first 8 mm of a print have nothing far enough under the nozzle to score.
- A part that stops growing (a clog) shows slowly: its missing top has to sink 8 mm
  before it is scored, and on a straight-sided part the band from 8 to 50 mm looks much
  the same either way (a still scored as 57 layers further on still scored 70 to 80%).
- The camera's model is fitted to points from the nozzle's plane down to 200 mm below
  it. Above the plane (the frame's top third) nothing was measured, so it is only
  extended there.
- Both camera fits need light plastic on the plate; the comparison doesn't.
- A light part loses its outline where it stands in front of the chamber's white air
  filter box, which lowers its score.
- A part that comes loose but stays in place, and strands, look like a good print to the
  comparison. (The checks without AI look for strands.)
- The comparison gives the whole plate one score, which barely moves when one thin part of
  many falls. The checks score each part.
- The render's shading only approximates the chamber's lights; the comparison uses
  outlines, not shading.

## Calibrating the camera

The renderer needs a model of the camera: where it sits, where it points, and its lens.
`cameras/p1s.json` is one P1S's, a starting point; fit your own from a calibration run
(white posts printed over the whole plate, seen with the bed at many heights), with
`calibrate.py` and `fit_markers.py`. The model then places the posts to within about
half a pixel. [docs/calibration.md](docs/calibration.md) has the steps, how the fit
works, how to tell a good fit, and why a fit from an ordinary print (`fit_camera.py`)
isn't enough.

![The fitted model's outline of every calibration post](docs/images/fit-bed-8mm.jpg)

## License

MIT; see `LICENSE`.
