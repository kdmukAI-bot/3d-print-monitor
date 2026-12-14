"""The checks that need no AI, on every still of a print: whether each part still stands
(part_check.py), and whether there is filament where none should be (out_of_place.py).

They rest on the bed being where the layer says it is. It isn't during a pause or while
the nozzle heats again after one, nor once the last layer is done, so a still is judged
only while the stage is "printing", and after a pause only from the next layer on. Nor is
it during a filament change, when the printer lowers the bed and still reports the stage
as "printing": a still isn't judged while the toolhead is away from the layer's moves.
"""
from dataclasses import dataclass, field

import numpy as np
from scipy import ndimage as ndi

import compare
import out_of_place
import part_check
import toolhead

FIRST = 10  # the first layer judged: before it, there is too little to see
HOLD = 5  # stills in a row with something out of place before it counts
NEW = 25  # px from anything already reported for something to count as new


@dataclass
class Look:
    """What the checks made of one still."""
    time: float
    layer: int  # the last finished one
    image: object  # a PIL image
    hidden: np.ndarray  # pixels that the toolhead may cover
    scores: dict  # part: share of its outline seen, or None
    gone: frozenset  # parts that failed or were skipped
    skipped: frozenset
    marks: np.ndarray  # pixels that are out of place
    failed: set = field(default_factory=set)  # parts that failed with this still
    strange: bool = False  # something new out of place has held for HOLD stills

    @property
    def problem(self):
        return bool(self.failed or self.strange)


class Checks:
    def __init__(self, job, lib, plate=None):
        """lib: the toolhead.Library; plate: the empty_plate.EmptyPlate for the job's
        plate, if there is one."""
        self.job, self.lib = job, lib
        self.path = toolhead.PathMask(lib, job.path)
        self.parts, self.finder = part_check.Standing(), out_of_place.Finder(job, plate)
        self.paused, self.held = None, 0  # paused: the layer of a pause, until it is over
        self.known = np.zeros(self.finder.shape, bool)  # where something was reported

    def toolhead(self, image, layer, skip=()):
        """Pixels that the toolhead may cover in a still, or None while it is away from
        the layer's moves, as during a filament change."""
        stretches = self.path.of_layer(layer, skip)
        if stretches is None:  # no moves to go by
            return compare.toolhead_mask(self.lib, self.job.tp, layer, image)
        return self.path.mask(image, stretches, image.size)

    def add(self, image, time, layer, status, stage, skip=()):
        """Take in a still: a Look, or None if it can't be judged. layer, status, and
        stage are the printer's; skip holds the label IDs of the objects being skipped."""
        if status == "pause":
            self.paused = layer
        if (status, stage) != ("running", "printing") or layer < FIRST:
            return None
        if layer not in self.job.tp.layer_z or self.paused == layer:
            return None
        if self.paused is not None:
            self.paused, self.held = None, 0
            self.parts.restart()
            self.finder.forget()
            self.known[:] = False
        done, skip = layer - 1, [i for i in skip if i in self.job.names]
        skipped = frozenset(self.job.names[i] for i in skip)
        hidden = self.toolhead(image, layer, skip)
        if hidden is None:  # the toolhead is away, and the bed may be lowered
            return None
        scores = part_check.score(self.job, done, image, hidden)
        failed = self.parts.add(scores, skipped)
        gone = frozenset(self.parts.failed) | skipped
        marks = self.finder.add(image, done, hidden, gone)
        # What was reported moves down with the plate, or hangs from the toolhead, so each
        # still widens the known area around whatever touches it.
        new = out_of_place.patches(marks & ~self.known)
        self.held = self.held + 1 if new.any() else 0
        strange = self.held >= HOLD
        if strange or failed:
            self.known |= ndi.binary_dilation(marks, iterations=NEW)
            self.held = 0
        elif marks.any() and not new.any():
            self.known |= ndi.binary_dilation(marks, iterations=NEW)
        return Look(time, done, image, hidden, scores, gone, skipped, marks, failed, strange)
