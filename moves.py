"""The nozzle's path in time: every move of a layer, travels included, laid out from the
G-code's feed rates, accelerations, and corners.

The printer reports only its layer, but a still shows where the toolhead is. With the path
in time, that place says which moves the still can have caught (toolhead.PathMask) and how
far into the layer the printer is (progress.py).
"""
import math

import numpy as np

from toolpath import CHANGE, LABEL_START, LABEL_STOP, TOOL, WORD

DT = 0.01  # s between samples along the path
CORNER = 9.0  # mm/s: the speed change allowed at a corner (the P1S's jerk setting)
LIFT = 0.03  # s for a spiral Z lift, a small circle in place
CHORD = 1.0  # longest chord, in mm, when an arc is split


class Moves:
    """layers: {layer: array of the points the nozzle passes, in order}, with the columns
    X, Y, speed (mm/s), acceleration (mm/s2), wait before the move (s), feature (an index
    into features, or -1 for a travel), object (a label ID, or -1), filament (as in
    toolpath.Toolpath.tool), and whether the move is part of a filament change or of the
    end, after the last layer's plastic (1 or 0): then the bed is lowered and the toolhead
    goes to the cutter and the purge chute."""

    def __init__(self, text):
        self.features, rows, layer = [], {}, 0
        x = y = 0.0
        feed, acc, wait, kind, obj, tool, changing = 100.0, 10000.0, 0.0, -1, -1, 0, 0

        def add(px, py, lays):
            nonlocal wait
            rows[layer].append((px, py, feed, acc, wait, lays, obj, tool, changing))
            wait = 0.0

        for line in text.splitlines():
            if line.startswith(";"):
                c = line[1:].strip()
                if c.startswith("layer num/total_layer_count:"):
                    layer = int(c.split(":")[1].split("/")[0])
                    rows[layer] = [(x, y, feed, acc, 0.0, -1, -1, tool, changing)]
                elif c.startswith("FEATURE:"):
                    name = c[8:].strip()
                    if name not in self.features:
                        self.features.append(name)
                    kind = self.features.index(name)
                elif c.startswith(LABEL_START):
                    obj = int(c.rsplit(":", 1)[1])
                elif c.startswith(LABEL_STOP):
                    obj = -1
                continue
            if not line.strip():
                continue
            cmd = line.split(None, 1)[0]
            picked, change = TOOL.fullmatch(cmd), CHANGE.match(line.strip())
            if picked and int(picked.group(1)) < 255:
                tool = int(picked.group(1))
            if change:
                changing = 1 - int(change.group(1))
            if not layer:
                continue
            w = dict(WORD.findall(line.split(";", 1)[0][len(cmd):]))
            if cmd == "M204" and "S" in w:
                acc = float(w["S"])
            if cmd not in ("G0", "G1", "G2", "G3"):
                continue
            if "F" in w:
                feed = float(w["F"]) / 60
            nx, ny = float(w.get("X", x)), float(w.get("Y", y))
            lays = kind if float(w.get("E", 0)) > 0 else -1
            if cmd in ("G0", "G1"):
                if nx == x and ny == y:  # a retraction, a lift, or a feed rate alone
                    wait += abs(float(w.get("E", 0))) / max(feed, 1)
                    continue
            elif "P" in w:
                wait += LIFT
                continue
            else:
                cx, cy = x + float(w.get("I", 0)), y + float(w.get("J", 0))
                r, a0 = math.hypot(x - cx, y - cy), math.atan2(y - cy, x - cx)
                sweep = math.atan2(ny - cy, nx - cx) - a0
                if cmd == "G3" and sweep <= 0:  # counterclockwise
                    sweep += 2 * math.pi
                elif cmd == "G2" and sweep >= 0:  # clockwise
                    sweep -= 2 * math.pi
                n = max(1, math.ceil(abs(sweep) * r / CHORD))
                for i in range(1, n):
                    a = a0 + sweep * i / n
                    add(cx + r * math.cos(a), cy + r * math.sin(a), lays)
            add(nx, ny, lays)
            x, y = nx, ny
        if rows:
            last = rows[max(rows)]
            laid = [i for i, r in enumerate(last) if r[5] >= 0]
            for i in range(laid[-1] + 1 if laid else 0, len(last)):
                last[i] = last[i][:8] + (1,)
        self.layers = dict((k, np.array(v, float)) for k, v in rows.items())

    def layer(self, n, skip=()):
        """A layer's points, without the moves of the objects being skipped."""
        m = self.layers.get(n, np.zeros((0, 9)))
        return m[~np.isin(m[:, 6], list(skip))] if skip else m


def in_time(m):
    """(the nozzle's XY every DT seconds along a layer's points, the time it reaches each
    point)."""
    p, v, a, wait = m[:, :2], m[1:, 2], m[1:, 3], m[1:, 4]
    length = np.hypot(*np.diff(p, axis=0).T)
    n = len(length)
    if n == 0:
        return p, np.zeros(len(p))
    u = np.diff(p, axis=0) / np.maximum(length, 1e-9)[:, None]
    speed = np.zeros(n + 1)  # at each point
    turn = np.hypot(*(u[1:] - u[:-1]).T)  # twice the sine of half the turn
    speed[1:-1] = np.minimum(np.minimum(v[1:], v[:-1]), CORNER / np.maximum(turn, 1e-3))
    speed[:-1][wait > 0] = 0
    for i in range(n):  # no faster than it can have sped up to, or can slow down from
        speed[i + 1] = min(speed[i + 1], math.sqrt(speed[i] ** 2 + 2 * a[i] * length[i]))
    for i in range(n - 1, -1, -1):
        speed[i] = min(speed[i], math.sqrt(speed[i + 1] ** 2 + 2 * a[i] * length[i]))
    ts, ss, t, s, reach = [0.0], [0.0], 0.0, 0.0, [0.0]
    for i in range(n):
        v0, v1, whole = speed[i], speed[i + 1], length[i]
        if wait[i]:
            t += wait[i]
            ts.append(t)
            ss.append(s)
        top = min(v[i], math.sqrt((2 * a[i] * whole + v0 ** 2 + v1 ** 2) / 2))
        top = max(top, v0, v1, 1.0)
        up, down = (top ** 2 - v0 ** 2) / (2 * a[i]), (top ** 2 - v1 ** 2) / (2 * a[i])
        flat = max(0.0, whole - up - down)
        for va, vb, q in ((v0, top, up), (top, top, flat), (top, v1, down)):
            if q <= 0:
                continue
            k = max(1, int(q / 4)) if va != vb else 1
            took, rate = 2 * q / (va + vb), (vb ** 2 - va ** 2) / (2 * q)
            for j in range(1, k + 1):  # steps equal in time
                tau = took * j / k
                ts.append(t + tau)
                ss.append(s + va * tau + 0.5 * rate * tau * tau)
            t, s = ts[-1], ss[-1]
        reach.append(t)
    at = np.interp(np.arange(0, t + DT, DT), ts, ss)
    run = np.concatenate([[0.0], np.cumsum(length)])
    return np.c_[np.interp(at, run, p[:, 0]), np.interp(at, run, p[:, 1])], np.array(reach)
