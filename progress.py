"""How far into its layer the printer is. It reports only the layer, but the toolhead's
places in the last SPAN seconds of stills fit the layer's path in time at one moment only.
"""
from functools import lru_cache

import numpy as np

import moves
import toolhead

SPAN = 24.0  # s of stills used: about a layer
SLACK = 6.0  # s: the reported layer may lag this much
RATES = np.arange(0.90, 1.161, 0.02)  # seconds of the path per second of the clock
AROUND = 0.8  # s: how far the last still alone may move the moment


class Timeline:
    """The path from two layers before a layer to one after it: xy every moves.DT seconds,
    when each layer starts, and for each layer, when the nozzle reaches each of its
    points."""

    def __init__(self, path, layer, skip=()):
        xy, self.starts, self.points, t = [], {}, {}, 0.0
        for k in range(layer - 2, layer + 2):
            m = path.layer(k, skip)
            if len(m) < 2:
                continue
            p, reached = moves.in_time(m)
            self.starts[k], self.points[k] = t, (m, reached + t)
            xy.append(p)
            t += len(p) * moves.DT
        self.xy = np.concatenate(xy)

    def at(self, t):
        """(the nozzle's X and Y, the layer) at a moment."""
        i = min(len(self.xy) - 1, max(0, round(t / moves.DT)))
        return self.xy[i], max((k for k, s in self.starts.items() if s <= t),
                               default=min(self.starts))


class Progress:
    def __init__(self, lib, path):
        self.lib, self.stills = lib, []  # (clock, layer, score of each library still)
        self.began = {}  # layer: the clock at its first still
        self.last = None  # the last answer: (layer, skip, moment, clock)
        self.timeline = lru_cache(2)(lambda layer, skip: Timeline(path, layer, skip))
        self.tree = toolhead.cKDTree(lib.pos)

    def add(self, image, clock, layer, skip=()):
        """Take in a still: (the moment on the timeline, the timeline)."""
        self.stills = [s for s in self.stills if clock - s[0] <= SPAN]
        self.stills.append((clock, layer, self.lib.scores(image).astype(np.float32)))
        self.began = dict((k, c) for k, c in self.began.items() if k >= layer - 1)
        self.began.setdefault(layer, clock)
        line = self.timeline(layer, frozenset(skip))
        idx, n = self.tree.query(line.xy)[1], round(0.15 / moves.DT)
        match = [np.convolve(s[idx], np.ones(n) / n, "same") for _, _, s in self.stills]
        # Where the printer should be: on from the last answer, on the same layer, or else
        # from the layer's first still. A long gap since the last still was a pause.
        if self.last and self.last[:2] == (layer, frozenset(skip)):
            gap = clock - self.last[3]
            mid = self.last[2] + (gap if gap <= SPAN else 0.0)
        else:
            mid = line.starts.get(layer, 0.0) + clock - self.began[layer]
        grid = np.arange(max(0, int((mid - SLACK) / moves.DT)),
                         min(len(idx), int((mid + SLACK) / moves.DT)), 2)
        if not len(grid):
            t = min(mid, (len(idx) - 1) * moves.DT)
            self.last = layer, frozenset(skip), t, clock
            return t, line
        best, t = -np.inf, mid
        for rate in RATES:
            total = np.zeros(len(grid))
            for (c, _, _), m in zip(self.stills, match):
                j = grid - round((clock - c) * rate / moves.DT)
                total += np.where(j >= 0, m[np.clip(j, 0, len(m) - 1)], 0.0)
            if total.max() > best:
                best, t = total.max(), grid[int(total.argmax())] * moves.DT
        t = self.refine(line, t)
        self.last = layer, frozenset(skip), t, clock
        return t, line

    def refine(self, line, t):
        """The moment near t whose place best matches the last still alone."""
        j = np.arange(max(0, round((t - AROUND) / moves.DT)),
                      min(len(line.xy), round((t + AROUND) / moves.DT) + 1))
        d, i = self.tree.query(line.xy[j], k=4)
        w, n = 1 / (d + 0.5), round(0.15 / moves.DT)
        s = (self.stills[-1][2][i] * w).sum(1) / w.sum(1)
        s = np.convolve(np.pad(s, (n // 2, n - 1 - n // 2), "edge"), np.ones(n) / n, "valid")
        s -= 0.004 * np.abs(j * moves.DT - t) / AROUND  # at a standstill, stay near t
        return j[int(np.argmax(s))] * moves.DT
