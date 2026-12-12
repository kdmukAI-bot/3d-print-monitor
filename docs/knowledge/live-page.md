# The live page: drawing on demand and keeping up

How the live page (`live_page.py`, `composite.py`) stays close to the camera without
costing anything while no one watches, and the traps met building it. What the page
shows and its settings: [`../live-page.md`](../live-page.md).

## Someone watching is a request in the last few seconds

The page asks for the monitor's status about once a second. That request is the only sign
of a viewer: the monitor draws while one came in the last 5 seconds, and stops otherwise.
Nothing needs to register or sign off, a closed tab or a lost phone connection simply
stops asking, and any number of viewers share the same pictures.

A browser keeps running timers in a hidden tab, only more slowly, so a forgotten tab would
count as watching. The page stops asking on the Page Visibility API's `visibilitychange`
event, and starts again the moment the tab shows.

Anything else that follows the print, such as a dashboard card, must not count as a
viewer when it only wants the printer's state: it asks with `/status?watch=0`, and plain
`/status` only while it shows the drawn pictures to someone.

## A still's work and a layer's work

The pictures split into what changes with each still and what changes only with the
layer:

- **Each still** (about 0.6 s on a Ryzen 5 5600X): the camera's picture with the supports
  outlined, the printhead's outline, the layer's lines, and the nozzle's place.
- **Each layer** (about 5 s): the parts' and supports' surfaces as the camera sees them,
  their light from each of the chamber's lamps with the shadows the print casts, the
  supports' outlines, the outline of what is still to come, and the synthetic view
  without the moment's marks.

Near the top of a tall print, a layer can take less time than its own work. So a still
never waits for its layer's work. While someone watches, the next layer's is worked out
in a background thread during the current one, and a still whose layer isn't ready yet is
drawn with the work of a layer or two before. A layer is 0.1 to 0.3 mm, so the stand-in
can't be seen, while the toolhead, the layer's lines, the checks' results, and the layer
number all come from the still itself.

## Traps

- **The drawing can't be a thread of the monitor.** Its numpy work would hold Python's
  lock for long stretches, and the checks, which must keep up with every still, would wait
  on it. It runs as a separate process at a low priority (`nice` 10).
- **It is started with `subprocess`, not `multiprocessing`.** The monitor runs as a script
  (`__main__`), and the end-to-end tests run it with `runpy`. `multiprocessing`'s "spawn"
  runs the parent's main module again in the child, and "fork" copies a process whose
  other threads (the printer's connection, the camera) may hold locks at that moment. A
  plain child process that reads pickled requests from stdin and writes pictures to stdout
  has neither problem, and it ends by itself when the monitor does, since its stdin
  closes.
- **Nothing else may write to that stdout.** A stray `print` would corrupt the pictures'
  stream, so `composite.py` points `sys.stdout` at stderr, which goes to its log.
- **`Job.scene`'s cache isn't safe from two threads.** It deletes its oldest entry when
  full, and two threads doing so at once can fail. The background thread draws the scene
  itself (`Job._draw`) and keeps it with that layer's work.
- **The C renderer's camera table must outlive the view that points to it.** The `View`
  structure holds a raw pointer to a numpy array of the lens's table, and the two are
  cached together. Two threads making the same entry at once could replace the cached
  array while one still uses its pointer, so the cache is filled under a lock.
- **Hand the page each still before the checks judge it.** The checks take about 0.4 s a
  still, more while the drawing runs. The page gets the still first, and what the checks
  make of it after; until then, the last still's results stand in, which change slowly
  anyway.
- **After a pause, draw nothing until the next layer, as the checks do.** The status is
  back to "running" while the nozzle heats again, but the bed is still a few millimeters
  low, so a picture drawn then puts every outline above its part. And the stand-in
  results are from before the pause: what they marked out of place may have been taken
  off the plate during it (a fallen part, say), so the page drops those marks until the
  checks judge again.
- **Swap in a new picture only once it has loaded.** The pictures are sent with
  `Cache-Control: no-store`, so setting an `<img>`'s `src` again fetches it again, and a
  half-loaded picture flickers. The page loads each new one into an `Image` off screen and
  replaces the element when it is complete.
- **A spinner for any lag would never go away.** While someone watches, each picture
  trails the camera by about a still. The page counts a picture as out of date only when
  it is from an earlier layer or more than 10 seconds behind the newest still, and shows
  the spinner only once that has lasted 2 seconds, so the brief catch-up at each new layer
  doesn't flash it.
