"""Is each part still standing? Scores every part of a plate on its own, by the share of
its outline that a still shows, and says when one has failed.

Only the outline in the open counts. An edge found under the toolhead's mask proves
nothing, since the toolhead has edges of its own. One still proves nothing either, so a
part has failed when the median of its last WINDOW scores is under FAIL, after it once
held GOOD.
"""
from collections import defaultdict, deque

import numpy as np

import compare

WINDOW, GOOD, FAIL = 8, 0.8, 0.5
LEAST = 12  # outline pixels in the open, at least, for a score


def score(job, layer, image, hidden):
    """{part: the share of its outline in the open that the still shows, or None when too
    little of it is in the open}. layer: the last finished layer; hidden: the pixels that
    the toolhead may cover."""
    gx, gy = compare.gradient(np.asarray(image))
    limit = compare.CONTRAST * np.median(np.hypot(gx, gy))
    out = {}
    for name, (_, (xs, ys, nx, ny)) in job.scene(layer).items():
        k = ~hidden[ys, xs]
        if name not in job.checked:
            continue
        if k.sum() < LEAST:
            out[name] = None
            continue
        seen = compare.support(gx, gy, xs[k], ys[k], nx[k], ny[k]) > limit
        out[name] = float(seen.mean())
    return out


class Standing:
    """Follows every part's scores. failed: the parts that are down now."""

    def __init__(self):
        self.last = defaultdict(lambda: deque(maxlen=WINDOW))
        self.good, self.failed = set(), set()

    def add(self, scores, skipped=()):
        """Take in a still's scores: the parts that failed with this one."""
        new = set()
        for name, s in scores.items():
            if s is None or name in skipped:
                continue
            q = self.last[name]
            q.append(s)
            if len(q) < WINDOW:
                continue
            middle = float(np.median(q))
            if middle >= GOOD:
                self.good.add(name)
                self.failed.discard(name)
            elif middle < FAIL and name in self.good and name not in self.failed:
                self.failed.add(name)
                new.add(name)
        self.failed -= set(skipped)
        return new

    def restart(self):
        """Forget the scores, after a pause."""
        self.last.clear()
