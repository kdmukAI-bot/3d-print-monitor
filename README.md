# 3d-print-monitor

![A thin pin falls over in a recorded print, and the checks flag it](docs/images/splash.webp)

*A recorded print of eight parts, replayed through the checks without AI. A thin pin falls
over and sticks to the cone, and 8 seconds later it is flagged. Green: parts where the
G-code puts them. Red: where the pin should be, and filament where none should be. Yellow:
the printhead.*

Failure detection for a Bambu Lab P1S. It watches each print through the printer's own
camera, over your own network. When a print fails, it sends a Telegram alert with a
picture, and it can pause the print.

## How it works

- **Straight from the printer.** The printer reports its state, serves its chamber
  camera's stills, and keeps each job's G-code, all over the local network with its
  access code. Nothing else needs installing in between.
- **What should be there.** On a P1S the bed drops one layer at a time and the toolhead
  moves only in X and Y, so the layer being printed stays in the same place in the
  camera's frame. With a model of the camera, the G-code can be drawn as the print should
  look at any layer, from the camera's viewpoint.
- **Two ways of judging a still.** The AI review shows an AI agent a still every few
  minutes and asks whether the print looks right. The checks without AI compare every
  still with the G-code: is each part still standing, and is there filament where none
  should be? Either works alone. Together, the AI review gives a second opinion on
  whatever the checks find.
- **Calibration, once per printer.** For the drawing to land on the real print, the
  camera's model is fitted to your own printer from a calibration print. The checks and
  the live page need it; the AI review alone doesn't.
- **Where the toolhead is.** The toolhead and its gantry hide part of the camera's view,
  and the printer doesn't report where they are at the moment of a still. The
  calibration also takes a still of them at every quarter inch of the printable area. The
  checks compare each still with those to find the toolhead, and they skip what it hides
  ([how](docs/calibration.md#the-toolhead-library)).

![A figure partway through printing: the camera's still, and the live page's composite of it](docs/images/composite-closeup.jpg)

*Layer 450 of a 602-layer print, close up: the camera's still, and the same still as the
[live page](docs/live-page.md) draws it. Green: the figure's outline, where the G-code
puts it. White: the edges of the supports. Where supports stand in front of the figure,
the composite draws the figure from the G-code, as if seen through them. The layer being
printed is in color, and the printhead is outlined in yellow.*

## What's in it

- **The monitor** follows every print. It sends a message when a print starts and ends,
  and an alert with a picture when the printer reports an error or a print is failing.
  After repeated problems, it pauses the print. [docs/monitor.md](docs/monitor.md)
- **The checks without AI** (optional) judge every still, one every second or two, and
  find a fallen part within seconds. [docs/checks.md](docs/checks.md)
- **The live page** (optional) is a web page, served by the monitor, that shows the print
  as it happens: the camera's still, the print as its G-code has it, and the two
  combined. [docs/live-page.md](docs/live-page.md)
- **The renderer and the comparison** draw the print as its G-code has it at any layer,
  and score how well a still matches. [docs/rendering.md](docs/rendering.md)
- **The calibration** fits the camera's model, and records how the toolhead and the empty
  plate look. [docs/calibration.md](docs/calibration.md)

## Built and tested with

- **One P1S,** with its 1280 x 720 chamber camera. The X1 series shares the layout (a bed
  that drops, a toolhead that moves only in X and Y), but its camera sends video in a
  way that `printer.py` can't read.
- **The A1,** whose bed slides, gets the AI review and the printer's errors, but not the
  checks without AI. The state, the stills and the job's file have been read from a real
  A1, but the AI review hasn't judged one yet: see [docs/a1.md](docs/a1.md).
- **Pause** has so far been tested only with a stand-in printer (`tests/stand_in.py`)
  replaying a recorded print. The state, the camera's stills, and the job's file have
  been read from the real P1S.
- **The AI review** was built and tested only with Claude, through the Claude Code CLI on
  a Claude plan. Another AI agent would need its own adapter: see
  [docs/monitor.md](docs/monitor.md#the-ai-agent).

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
- **The AI agent's command-line tool,** logged in, for the AI review (see above). With
  `--no-ai`, the monitor watches without one.
- **Python 3.11 or later.** The monitor alone needs nothing more; everything else needs
  numpy, Pillow, and SciPy. The live page's pictures also need gcc, with OpenMP (Debian
  and Ubuntu: `build-essential`).

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
mkdir -p ~/.config/3d-print-monitor && cp config.example.toml ~/.config/3d-print-monitor/config.toml
```

Fill in `config.toml`: the printer's address and serial number, the access code's file,
and the Telegram files. Then run the monitor as a user service, so it waits for each
print, watches it, and waits for the next. Edit the paths in `3d-print-monitor.service`
first:

```
cp 3d-print-monitor.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now 3d-print-monitor
loginctl enable-linger "$USER"   # start at boot without a login
```

The P1S's camera serves two programs at once, and the monitor needs one of the two while
a print runs. A program that keeps it open all day, as Home Assistant's Bambu Lab
integration does, is best turned off there (its "Camera" switch).

## Options

On the service's command line:

- `--every SECONDS`: time between the AI review's looks at a still (default 180). With
  the checks without AI on, 900 is enough.
- `--model`: the AI agent's model (default `sonnet`).
- `--pause-after N`: problem verdicts without an OK before pausing (default 2, 0 for
  never).
- `--part TEXT`: what is printing, in words, for the AI review. For an unusual part, say
  which way intended features (pockets, holes, overhangs) face, so they aren't taken for
  damage.
- `--no-ai`: no AI review. The checks without AI still alert and pause; see
  [what changes](docs/monitor.md#without-the-ai-review).
- `--record FOLDER`: with the checks without AI on, keep every still of each print, to
  [replay later](docs/checks.md#trying-them-on-a-recording).
- `--once`: one look by the AI review at the current still, printed, with no alerts.
- `--config FILE`: the settings file, if not `~/.config/3d-print-monitor/config.toml`.

In the settings file:

- `[printer]` and `[telegram]`: where the printer is, and where the alerts go.
- `crop_top`, under `[camera]`: rows cut off the top of each still before the AI review
  sees it ([why](docs/monitor.md#cropping-what-the-ai-review-sees)).
- `[checks]`: the checks without AI ([turning them on](docs/checks.md#turning-them-on)).
- `[page]`: the live page ([turning it on](docs/live-page.md#turning-it-on)).

## More

- [docs/knowledge/](docs/knowledge/): the traps and rules found building this, for anyone
  doing something similar: the P1S camera's geometry, finding failures without AI, and
  how the live page keeps up.
- The tests: `.venv/bin/python -m unittest discover tests`. The connection tests need the
  `openssl` command.

## License

MIT; see `LICENSE`.
