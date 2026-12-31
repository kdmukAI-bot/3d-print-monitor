"""Where the bed is in a time-lapse picture, on a printer whose bed slides (the A1).

The bed carries the print back and forth while it prints, and the printer doesn't report
where the bed is, so most stills can't be laid over the G-code. Its own time-lapse is the
exception: once in every layer the G-code moves the toolhead off to the side, brings the
bed to one place, waits, and takes a picture (M971). The slicer writes those moves into
every job printed by layer, and the printer makes them when time-lapse is on.
"""
import re
from dataclasses import dataclass

from toolpath import WORD


@dataclass(frozen=True)
class Park:
    """The nozzle's place, in the G-code's coordinates, when a picture is taken. The bed
    has slid until y is under the nozzle."""
    x: float
    y: float
    z: float


def slides(text):
    """Whether a job's G-code is for a printer whose bed slides."""
    return bool(re.search(r"^; printer_structure = i3\s*$", text, re.M))


def parks(text):
    """{layer: Park} for every layer with a time-lapse picture. The layer is the one being
    printed: the slicer can put the picture partway through it."""
    out, at, layer = {}, dict(X=0.0, Y=0.0, Z=0.0), 0
    for line in text.splitlines():
        if line.startswith("; layer num/total_layer_count:"):
            layer = int(line.split(":")[1].split("/")[0])
            continue
        code = line.split(";", 1)[0].split(None, 1)
        if not code:
            continue
        if code[0] in ("G0", "G1", "G2", "G3") and len(code) > 1:
            at.update((k, float(v)) for k, v in WORD.findall(code[1]) if k in at)
        elif code[0] == "M971" and layer:
            out.setdefault(layer, Park(at["X"], at["Y"], at["Z"]))
    return out
