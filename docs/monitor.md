# The monitor

`monitor.py` stays connected to the printer, which reports its state as it changes. It
waits for a print, watches it to the end, and waits for the next. Setup and the options
are in the [README](../README.md).

## During a print

Every `--every` seconds (default 180), the AI review takes a still and asks an AI agent
whether the part is still standing and printing cleanly. It sends:

- the still
- the last still judged ok
- the slicer's preview of the plate, from the job's file, which the monitor fetches from
  the printer
- the current layer, and the `--part` description, if any

With [the checks without AI](checks.md) on, they judge every still as well, and the AI
review is run on whatever they find. Its routine looks can then be rarer: `--every 900`
is enough. If the checks stop working during a print, the monitor goes back to a look
every 180 seconds.

## What goes to Telegram

Only what needs attention:

- a problem: the first two problem verdicts without an OK, then every fifth
- a printer or HMS error
- three unclear stills in a row, past the first layers
- two checks with no fresh still
- five minutes without a connection to the printer during a print
- three checks with no answer from the AI agent
- a Pause that the printer didn't follow

It also sends one message with a still when it starts watching a print, and one when the
print ends. The first carries the [live page](live-page.md)'s address, when the page is
on. The last still is taken once the toolhead has parked and before the bed drops, while
the print is still in view. Routine checks go only to the log.

## Pausing

After `--pause-after` problem verdicts without an OK (default 2, 0 for never),
the monitor pauses the print. If the checks without AI find a part down, it pauses
at once if the AI review agrees or can't be run (or with `--no-ai`).

Missing pictures, unclear judgments and AI errors during routine checks leave
the count unchanged.
Before sending a pause the monitor checks that the printer still reports the same
running task, with pausing available and no jump back to an earlier layer. A name
and layer count cannot distinguish every reprint. Use `--pause-after 0` for
alerts alone. The monitor reports when it sends a pause request. It confirms
the pause only when the printer reports it. If the print is still running
after two minutes, the monitor sends a warning.

After a pause, whoever pressed it, the count of problem checks starts again. The AI
review is told that a person resumed the print, and which objects were skipped, so it
doesn't report what that person has already seen.

Pausing needs the printer's Developer Mode (see the README's setup). Without it, the
alerts still come, and the message at the start of each print says that it can't pause.

## Without the AI review

With `--no-ai`, the monitor runs no AI review and needs no AI agent. The checks without AI
still judge every still, their findings still go to Telegram (with their picture, as they
found them) and count toward a pause, and the live page works as before. What is lost:

- the AI review's second opinion on each finding, which weeds out false alarms
- its look at a still every `--every` seconds, which catches what the checks don't look
  for

Without the AI review and without the checks, the monitor reports only printer errors and
the start and end of each print.

## The AI agent

Two functions in `monitor.py` hold all that is particular to the AI agent it was built
with ([see the README](../README.md#built-and-tested-with)): `find_claude` finds its CLI,
and `ask_claude` sends it the prompt and the pictures and returns its answer. Another
agent would need its own pair: one that takes text and images and returns text. The rest
of the AI review (what it is shown, the JSON verdict it must reply with, and what
follows) is the same for any agent.

Why it is set up this way:

- **A mid-size vision model.** The judgment is visual and the scene is busy: a fixed
  wide-angle camera, a bed that sinks as the part grows, a toolhead that hides part of
  the frame, glue marks on the plate. A smaller, cheaper model was more likely to miss a
  tangle of strands or raise false alarms. A look takes about 6 seconds.
- **A CLI on a plan, not an API.** The images go in as base64 blocks in one
  `--input-format stream-json` message, so the agent needs no tools (`--tools ""`), and
  `--system-prompt` replaces the CLI's own prompt. `--bare` would skip more start-up but
  accepts only an API key.

## The log and the stills

The log is `~/.cache/3d-print-monitor/monitor.log`, beside the stills: the last 40 judged
ok and every one judged a problem. `--record FOLDER` keeps every still of each print as
well, for [trying the checks on a recording](checks.md#trying-them-on-a-recording): about
170 MB per hour of printing.

## Cropping what the AI review sees

`crop_top`, under `[camera]` in the settings, cuts that many rows off the top of each
still before the AI review sees it, dropping the gantry and the toolhead's upper body. On
the P1S fitted here, 175 keeps the nozzle and the 20 mm above it in view anywhere over the
printable area. Why that number:
[knowledge/p1s-camera.md](knowledge/p1s-camera.md#rule-where-to-crop).

## Choices

- **A still every 3 minutes.** For a tall, thin part printing at about 12 seconds a
  layer, that is about 3 mm of height: if the part falls, little plastic goes into the
  air before the next check.
- **Straight to the printer,** with nothing in between to install: the printer gives its
  state, the camera's stills, and the job's file over the local network, and takes the
  Pause command there. The access code goes only to a device whose certificate is signed
  by Bambu Lab and made out to your printer's serial number.

## Files

| File | What it is |
|---|---|
| `monitor.py` | The monitor. Standard library only (Pillow for `crop_top` and for timing the last still), unless the checks are on. |
| `printer.py` | The connection to the printer: its state, the camera's stills, the job's file, and Pause. Standard library only. |
| `certs/bambu-ca.pem` | Bambu Lab's public certificate authorities, to tell that it is a Bambu printer that answers. |
| `config.example.toml` | The settings file, to copy to `~/.config/3d-print-monitor/config.toml`. |
| `3d-print-monitor.service` | A systemd user unit for the monitor. |
| `tests/stand_in.py` | A stand-in printer that replays a recorded print, for the tests. |
