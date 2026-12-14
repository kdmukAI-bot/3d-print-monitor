"""Read the G-code a Bambu Lab printer runs (from Bambu Studio or OrcaSlicer) into
extrusion segments: where the nozzle laid plastic, at what height, on which layer, and as
which feature (outer wall, sparse infill, brim, and so on) of which object, in which
filament (the AMS slot the G-code's T commands pick).

It reads a plain .gcode file or the .gcode.3mf sent to the printer (which holds
Metadata/plate_<n>.gcode). Arcs (G2 and G3, from the slicer's arc fitting) are split into
short straight chords. Layers are numbered as the printer reports them: the slicer's
"layer num" comments, from 1; anything extruded before the first one (the start G-code's
purge) is layer 0. Objects are numbered by the slicer's label IDs, which the printer also
uses to skip one.
"""
import math
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

ARC_CHORD = 0.5  # longest chord, in mm, when an arc is split into straight segments
WORD = re.compile(r"([A-Z])([-+]?[0-9]*\.?[0-9]+)")
OBJECT = re.compile(r"printing object (.*) id:\d+ copy \d+")
LABEL_START = "start printing object, unique label id:"
LABEL_STOP = "stop printing object, unique label id:"
TOOL = re.compile(r"T(\d+)")  # T0 to T254 pick a filament; T255 unloads, T1000 is a routine
CHANGE = re.compile(r"M62([01]) S\d+A")  # a filament change's start (M620) and end (M621)


@dataclass
class Toolpath:
    """Extrusion segments as parallel arrays, one entry per segment. z is the nozzle's
    height (the top of the line laid), height the layer height (the line's thickness)."""
    x0: np.ndarray
    y0: np.ndarray
    x1: np.ndarray
    y1: np.ndarray
    z: np.ndarray
    width: np.ndarray
    height: np.ndarray
    layer: np.ndarray
    feature: np.ndarray  # index into features
    obj: np.ndarray  # the object's label ID, or -1 outside any object
    tool: np.ndarray  # the filament: its index in the slicer's lists, such as its colors
    features: list = field(default_factory=list)
    layer_z: dict = field(default_factory=dict)  # layer number: nozzle height, mm
    settings: dict = field(default_factory=dict)  # the slicer's config block
    objects: dict = field(default_factory=dict)  # label ID: the object's name

    @property
    def layers(self):
        return max(self.layer_z) if self.layer_z else 0

    def nozzle_z(self, layer):
        """The nozzle's height once a layer is done: the layer's own, or the next layer's
        if that is lower, as when a print by object moves on to its next object and the
        bed rises again."""
        z = self.layer_z[layer]
        return min(z, self.layer_z.get(layer + 1, z))

    def select(self, mask):
        """A Toolpath of the segments where mask is true."""
        pick = dict((k, getattr(self, k)[mask]) for k in
                    ("x0", "y0", "x1", "y1", "z", "width", "height", "layer", "feature",
                     "obj", "tool"))
        return Toolpath(**pick, features=self.features, layer_z=self.layer_z,
                        settings=self.settings, objects=self.objects)

    def up_to(self, layer):
        """The segments printed by the end of the given layer."""
        return self.select(self.layer <= layer)

    def feature_mask(self, *names):
        idx = [self.features.index(n) for n in names if n in self.features]
        return np.isin(self.feature, idx)


def read_text(path):
    """The G-code in a .gcode file, or in the first plate of a .gcode.3mf."""
    path = Path(path)
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            names = sorted(n for n in z.namelist()
                           if re.fullmatch(r"Metadata/plate_\d+\.gcode", n))
            if not names:
                raise ValueError(f"{path} holds no Metadata/plate_<n>.gcode")
            return z.read(names[0]).decode("utf-8", "replace")
    return path.read_text("utf-8", "replace")


def plain_names(names):
    """{label ID: name} without file extensions, and with copies numbered."""
    out, used = {}, {}
    for i, name in names.items():
        name = re.sub(r"\.(stl|step|stp|3mf|obj)$", "", name, flags=re.I)
        used[name] = used.get(name, 0) + 1
        out[i] = name if used[name] == 1 else f"{name} {used[name]}"
    return out


def parse(text):
    """Parse G-code text into a Toolpath."""
    cols = dict((k, []) for k in ("x0", "y0", "x1", "y1", "z", "width", "height",
                                  "layer", "feature", "obj", "tool"))
    features, layer_z, settings = ["(none)"], {}, {}
    x = y = z = 0.0
    abs_xyz, abs_e, e_pos = True, False, 0.0
    layer, feat, width, height = 0, 0, 0.4, 0.2
    in_config, z_height = False, 0.0
    objects, name, obj, tool = {}, "object", -1, 0

    def add(xa, ya, xb, yb, zz):
        cols["x0"].append(xa)
        cols["y0"].append(ya)
        cols["x1"].append(xb)
        cols["y1"].append(yb)
        cols["z"].append(zz)
        cols["width"].append(width)
        cols["height"].append(height)
        cols["layer"].append(layer)
        cols["feature"].append(feat)
        cols["obj"].append(obj)
        cols["tool"].append(tool)

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line[0] == ";":
            c = line[1:].strip()
            if c == "CONFIG_BLOCK_START":
                in_config = True
            elif c == "CONFIG_BLOCK_END":
                in_config = False
            elif in_config and " = " in c:
                k, v = c.split(" = ", 1)
                settings[k.strip()] = v.strip()
            elif c.startswith("FEATURE:"):
                name = c[8:].strip()
                if name not in features:
                    features.append(name)
                feat = features.index(name)
            elif c.startswith("LINE_WIDTH:"):
                width = float(c[11:])
            elif c.startswith("LAYER_HEIGHT:"):
                height = float(c[13:])
            elif c.startswith("Z_HEIGHT:"):
                z_height = float(c[9:])
            elif c.startswith("layer num/total_layer_count:"):
                layer = int(c.split(":")[1].split("/")[0])
                layer_z[layer] = z_height
            elif c.startswith(LABEL_START):
                obj = int(c.rsplit(":", 1)[1])
                objects.setdefault(obj, name)
            elif c.startswith(LABEL_STOP):
                obj = -1
            elif OBJECT.match(c):
                name = OBJECT.match(c).group(1)
            continue
        code = line.split(";", 1)[0].strip()
        if not code:
            continue
        cmd = code.split(None, 1)[0].upper()
        picked = TOOL.fullmatch(cmd)
        if picked and int(picked.group(1)) < 255:
            tool = int(picked.group(1))
        elif cmd == "G90":
            abs_xyz = True
        elif cmd == "G91":
            abs_xyz = False
        elif cmd == "M82":
            abs_e = True
        elif cmd == "M83":
            abs_e = False
        elif cmd == "G92":
            w = dict(WORD.findall(code[3:].upper()))
            if "E" in w:
                e_pos = float(w["E"])
        elif cmd in ("G0", "G1", "G2", "G3"):
            w = dict(WORD.findall(code[len(cmd):].upper()))
            nx = float(w["X"]) if "X" in w else (0.0 if not abs_xyz else x)
            ny = float(w["Y"]) if "Y" in w else (0.0 if not abs_xyz else y)
            nz = float(w["Z"]) if "Z" in w else (0.0 if not abs_xyz else z)
            if not abs_xyz:
                nx, ny, nz = x + nx, y + ny, z + nz
            de = 0.0
            if "E" in w:
                ev = float(w["E"])
                de = ev - e_pos if abs_e else ev
                e_pos = ev if abs_e else e_pos + ev
            extruding = de > 0 and (nx != x or ny != y)
            if extruding and cmd in ("G2", "G3"):
                cx = x + float(w.get("I", 0.0))
                cy = y + float(w.get("J", 0.0))
                r = math.hypot(x - cx, y - cy)
                a0 = math.atan2(y - cy, x - cx)
                a1 = math.atan2(ny - cy, nx - cx)
                sweep = a1 - a0
                if cmd == "G3" and sweep <= 0:  # counterclockwise
                    sweep += 2 * math.pi
                elif cmd == "G2" and sweep >= 0:  # clockwise
                    sweep -= 2 * math.pi
                n = max(1, math.ceil(abs(sweep) * r / ARC_CHORD))
                px, py = x, y
                for i in range(1, n + 1):
                    if i == n:
                        qx, qy = nx, ny
                    else:
                        a = a0 + sweep * i / n
                        qx, qy = cx + r * math.cos(a), cy + r * math.sin(a)
                    add(px, py, qx, qy, z + (nz - z) * i / n)
                    px, py = qx, qy
            elif extruding:
                add(x, y, nx, ny, nz)
            x, y, z = nx, ny, nz

    arr = dict((k, np.asarray(v, dtype=np.int32 if k in ("layer", "feature", "obj", "tool")
                              else np.float32)) for k, v in cols.items())
    return Toolpath(**arr, features=features, layer_z=layer_z, settings=settings,
                    objects=plain_names(objects))


def load(path):
    return parse(read_text(path))


if __name__ == "__main__":
    import sys
    tp = load(sys.argv[1])
    print(f"{len(tp.x0)} segments, {tp.layers} layers, "
          f"top at {tp.layer_z.get(tp.layers)} mm")
    for i, name in enumerate(tp.features):
        m = tp.feature == i
        if m.any():
            length = np.hypot(tp.x1[m] - tp.x0[m], tp.y1[m] - tp.y0[m]).sum()
            print(f"  {name}: {m.sum()} segments, {length / 1000:.1f} m")
    xs = np.concatenate([tp.x0, tp.x1])
    ys = np.concatenate([tp.y0, tp.y1])
    print(f"  X {xs.min():.1f} to {xs.max():.1f}, Y {ys.min():.1f} to {ys.max():.1f}")
