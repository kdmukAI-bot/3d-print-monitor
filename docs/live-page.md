# The live page

With `[page]` on in the settings, the monitor serves a web page that shows the print as
it happens: the camera's latest still, the print as its G-code says it should look, the
two combined, and anything the checks find wrong. It updates by itself, and it is drawn
only while someone has it open.

![The live page during the test print, after the pin fell over](images/live-page.jpg)

**A static preview:** [`live-page-preview/`](live-page-preview/index.html) is the page
above saved at one moment of the test print, with its pictures and details. Open its
`index.html` in a browser from a copy of this repository. Nothing on it updates, and its
clock times show in your own time zone.

## What it shows

- **The header:** the job's name; the printer's state, layer, and percent done; and when
  the print started, with the printer's own estimate of the time left and the finish.
  During preparation and later filament changes it also names the current stage, such as
  heating the bed, homing, or levelling. An unfamiliar stage is shown by number.
  Bed and nozzle temperatures show the current and target values; connected AMS units
  show their temperature and humidity when reported. Humidity is a percentage if the
  printer reports one, otherwise the original AMS's 1–5 index (5 is driest). The loaded
  filament's source, type, color, and approximate remaining percentage appear when known.
  “More printer details” holds the reported fan speeds, speed mode, and Wi-Fi signal.
  When something has gone wrong, a red line under them says what: a part that failed
  (and whether it was skipped), something out of place, or a printer error. A part
  skipped from the printer's screen is listed there too. While the print goes as
  planned, there is no such line.
- **The views,** one at a time in one frame, under the header:
  - **Composite:** the camera's still with the parts seen through their supports, the
    layer's lines in color (in the filament's color once printed), and the printhead
    outlined in yellow. A part that failed or was skipped is a red ghost. Anything out
    of place is outlined in red and left as bright as the camera saw it, while the rest
    of the still is darkened. The camera's own picture and the expected view sit in its
    top corners.
  - **Camera:** its latest still, one every second or two.
  - **Expected:** the print as its G-code has it, from the camera's place and in the
    chamber's light, with the supports partly see-through, the outline of what is still
    to come, and the layer's lines as in the composite.
- **Latest,** at the bottom: the monitor's messages (the same ones it sends to Telegram)
  and the AI review's verdicts, newest first.

## Moving between the views

- Swipe or drag the frame sideways, use the arrows at its sides (they show while the
  mouse is over it) or the arrow keys, or pick a view by name under the frame. The views
  go round in a loop, so either direction reaches every one.
- The browser remembers the view last shown and opens on it next time. The composite is
  the first view on a first visit.
- The button in the frame's bottom right corner shows the view alone, full screen. The
  views still change the same ways there, and the button or Esc leaves. On an iPhone,
  which has no full screen for a page's parts, the view fills the browser's window
  instead.

## Reading it

- Under the frame, at the right: the layer the view shows, and how long ago its still
  was taken.
- A spinner over a picture means it is out of date (from an earlier layer, or more than
  10 seconds behind the newest still) and a newer one is being drawn. Out-of-date
  pictures stay up until the new ones are ready, so nothing goes blank.
- After a pause, the composite and the expected view wait for the next layer: until
  then the bed is a few millimeters low while the nozzle heats again, and the checks
  wait too.
- Until a print has a composite of its own (while the printer gets ready, and until the
  first is drawn), the composite's frame shows the camera's stills, marked "Camera" under
  the frame.
- With no picture yet, the frame says why: no camera still yet, the drawing waits for
  printing to start, the checks are off, or they stopped during this print (for example,
  when the printer never gave its file for the print).
- If the monitor stops answering, a banner says so, and the page picks up again by itself
  when the monitor is back. A reload is never needed, between prints included.

## Drawn only while someone watches

The page asks the monitor for its status about once a second, and the monitor draws the
composite and the expected view only while those requests come. A browser stops asking
while the page's tab is hidden, so a forgotten tab in the background costs nothing. Any
number of browsers can have the page open; the pictures are drawn once for all of them.

Another page can follow the print without starting the drawing: `/status?watch=0` gives
the same status but doesn't count as watching. The pictures themselves are at
`/camera.jpg`, `/composite.jpg`, and `/synthetic.jpg`, and asking for them doesn't count
either.

Two pictures are drawn even with no one watching: the expected view as a print starts,
so there is always one to show, and the last still's pictures as it ends.

**Speed.** On a Ryzen 5 5600X, a still's two pictures take about 0.6 seconds, and the
work for a new layer about 5 seconds more. That work is done in the background, during
the layer before, and a still never waits for it: until its own layer's work is ready, a
still is drawn with the work for a layer or two before. So while someone watches, the
pictures stay a few seconds behind the camera (1 to 6 in tests), and the drawing uses
about 1.3 cores on average. It runs in a process of its own, at a low priority, so the
checks never wait on it.

## Turning it on

The page needs the checks without AI (for the job's G-code, the fitted camera, and where
the printhead is), and gcc with OpenMP for the renderer (`build-essential` on Debian and
Ubuntu). Without them, it shows the camera's stills and the print's details only. It
needs no AI: with the monitor's `--no-ai`, the page is the same, less the AI review's
verdicts in its list.

```
[page]
enabled = true
host = "0.0.0.0"   # any address of this computer; the default, 127.0.0.1, is this computer only
port = 8765
link = "http://my-computer.local:8765/"   # optional: the address for messages
```

The page has no password: give `host` an address that only you can reach, such as your
local network or a VPN.

As a print starts, the monitor's Telegram message ends with the page's address, so a tap
opens it. That address is `link`, or without it `http://host:port/`, with the computer's
name in place of `0.0.0.0`. Set `link` to the address that your phone reaches this
computer by, such as its VPN address.

## The chamber's lights

The pictures are lit by lights fitted to a still of a finished print:
`cameras/p1s-lights.json` is one P1S's, fitted from a light gray print. Another P1S's
lights should be close, but you can fit your own from the still in the monitor's finish
message (the newest `*-finish.jpg` in its folder), of a plain, light-colored print, with
that job's file:

```
.venv/bin/python lighting.py job.gcode.3mf "$(ls -t ~/.cache/3d-print-monitor/*-finish.jpg | head -1)"
```

It writes `~/.local/share/3d-print-monitor/lights.json`, which the page then uses, and a
picture that sets the still beside the fit.

## Limits

- The yellow printhead outline is placed where the monitor estimates the printhead to be,
  and on some stills it is off.
- The lights are fitted to one chamber. A changed light or a very different filament
  color makes the expected view look less like the camera's still.
- The printer, AMS model, and firmware decide which readings are available. The P1S has
  no chamber-temperature sensor. A missing reading is not zero; filament remaining is
  only an estimate and is hidden when unavailable or ambiguous. Stage names and AMS
  fields follow community-documented MQTT reports and may change with firmware.
- No password, as above.

How it works inside, and the traps found building it:
[`knowledge/live-page.md`](knowledge/live-page.md).

## Files

| File | What it is |
|---|---|
| `live_page.py`, `live_page.html` | The page: its web server, what it draws when, and the page itself. Standard library only. |
| `composite.py` | Draws the page's pictures, in a process of its own. |
| `lighting.py` | How the chamber's lights fall on a print, for those pictures, and fitting them to a still of a finished print. |
| `render_fast.c`, `render_fast.py` | `render_layer.py`'s renderer in C, many times faster, for those pictures. Built with gcc on first use. |
| `cameras/p1s-lights.json` | One P1S's fitted chamber lights, a starting point for another. |
| `live-page-preview/` | The static preview: the page at one moment of the test print. |
