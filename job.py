"""A print job as the camera should see it, part by part: which pixels each object on the
plate should cover at a layer, and which outline edges it should show.
"""
import dataclasses
import math

import numpy as np
from scipy import ndimage as ndi

import compare
import moves
import render_layer
import toolpath

CLEAR, DEPTH = 1.0, 60.0  # mm below the nozzle's plane: the outline edges kept
STEP = 0.25  # mm between points along each line
# What a part's silhouette is made of. The rest lies inside it, and leaving it out makes
# drawing a layer several times faster.
SHELL = ("Outer wall", "Overhang wall", "Top surface", "Bottom surface", "Bridge",
         "Support", "Support interface", "Brim", "Prime tower")
SUPPORTS = ("Support", "Support interface", "Support transition")
WHOLE = "the print"  # the one part of a job whose G-code doesn't label its objects
LOOSE = "unlabeled"  # what is printed outside any object: a skirt, a prime tower


class Job:
    def __init__(self, text, cam):
        """text: the job's G-code (toolpath.read_text)."""
        self.tp, self.path, self.cam = toolpath.parse(text), moves.Moves(text), cam
        self.names = dict(self.tp.objects)  # label ID: name
        part = self.tp.layer > 0  # not the start G-code's purge line
        self.names[-1] = LOOSE if self.names else WHOLE
        shell = self.tp.feature_mask(*SHELL)
        self.shell = self.tp.select(part & (shell if shell.any() else True))
        held = self.shell.feature_mask(*SUPPORTS)
        self.bare, self.supports = self.shell.select(~held), self.shell.select(held)
        self.parts = {}  # name: the X and Y of its middle
        for i, name in self.names.items():
            m = part & (self.tp.obj == i)
            if m.any():
                self.parts[name] = ((self.tp.x0[m].min() + self.tp.x0[m].max()) / 2,
                                    (self.tp.y0[m].min() + self.tp.y0[m].max()) / 2)
        self._scenes = {}

    @property
    def checked(self):
        """The parts that can be judged."""
        return [n for n in self.parts if n != LOOSE]

    def distance(self, name):
        """How far a part stands from the camera."""
        x, y = self.parts[name]
        return math.hypot(x - self.cam.x, y - self.cam.y)

    def height(self, layer):
        """The nozzle's height above the plate once a layer is done, mm."""
        return float(self.tp.nozzle_z(layer))

    def scene(self, layer, scale=1, bare=False):
        """{part: (pixels it covers, its outline's xs, ys, and outward normals)} once a
        layer is done, at scale times the frame's size, leaving out the edges behind
        nearer parts. bare: without the parts' supports."""
        key = layer, scale, bare
        if key not in self._scenes:
            while len(self._scenes) > 5:
                del self._scenes[next(iter(self._scenes))]
            self._scenes[key] = self._draw(layer, scale, self.bare if bare else self.shell)
        return self._scenes[key]

    def _draw(self, layer, scale, shell):
        cam = enlarge(self.cam, scale)
        out, front = {}, np.zeros((cam.height, cam.width), bool)
        for name in sorted(self.parts, key=self.distance):
            label = next(i for i, n in self.names.items() if n == name)
            one = shell.select(shell.obj == label)
            if not (one.layer <= layer).any():
                continue
            pts, normals, _ = render_layer.surface_points(one, layer, STEP / scale, first=1)
            _, cov, z = render_layer.render(cam, pts, normals, np.full(3, 200.0))
            cov = ndi.binary_fill_holes(ndi.binary_closing(np.pad(cov, 4), iterations=2 * scale))
            cov = cov[4:-4, 4:-4]
            near = ndi.distance_transform_edt(np.isnan(z), return_distances=False,
                                              return_indices=True)
            xs, ys, nx, ny = compare.expected_edges(cov, z[tuple(near)], CLEAR, DEPTH)
            k = ~front[ys, xs]
            out[name] = cov, (xs[k], ys[k], nx[k], ny[k])
            front |= ndi.binary_dilation(cov, iterations=3 * scale)
        return out

    def body(self, layer, gone=()):
        """Pixels that the parts should cover once a layer is done."""
        out = np.zeros((self.cam.height, self.cam.width), bool)
        for name, (cov, _) in self.scene(layer).items():
            if name not in gone:
                out |= cov
        return out


def enlarge(cam, scale):
    """The camera with scale times as many pixels each way."""
    return dataclasses.replace(cam, f=cam.f * scale, u0=cam.u0 * scale, v0=cam.v0 * scale,
                               width=cam.width * scale, height=cam.height * scale)
