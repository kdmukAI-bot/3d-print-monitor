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
    printed: the slicer can put the picture partway through it. Raises ValueError for a
    picture taken where the G-code alone doesn't say the nozzle is: homed and not moved
    since, or with an axis renumbered by G92."""
    out, layer, absolute = {}, 0, True
    at = dict.fromkeys("XYZ")  # None: not known
    renumbered = set()
    for line in text.splitlines():
        if line.startswith("; layer num/total_layer_count:"):
            layer = int(line.split(":")[1].split("/")[0])
            continue
        code = line.split(";", 1)[0].upper().split(None, 1)
        if not code:
            continue
        cmd, rest = code[0], code[1] if len(code) > 1 else ""
        if cmd in ("G0", "G1", "G2", "G3"):
            for k, v in WORD.findall(rest):
                if k in at and absolute:
                    at[k] = float(v)
                elif k in at and at[k] is not None:
                    at[k] += float(v)
        elif cmd in ("G90", "G91"):
            absolute = cmd == "G90"
        elif cmd == "G28":
            for k in [k for k in "XYZ" if k in rest] or "XYZ":
                at[k] = None
                renumbered.discard(k)
        elif cmd == "G92":
            renumbered.update(k for k, _ in WORD.findall(rest) if k in at)
        elif cmd == "M971" and layer and layer not in out:
            if renumbered or None in at.values():
                raise ValueError(f"can't tell where the bed is for layer {layer}'s "
                                 "time-lapse picture from this G-code")
            out[layer] = Park(at["X"], at["Y"], at["Z"])
    return out
