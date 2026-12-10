#!/usr/bin/env python3
"""How bright the empty plate can look, from stills of it at many bed heights
(calibrate.py heights, with nothing on the plate).

    empty_plate.py HEIGHTS_DIR --type "Textured PEI Plate"     # make that plate's library

The toolhead and the gantry's rods shade part of the plate, and the shadows move with
them. Bare plate that comes out of a long shadow turns brighter and stays that way, just
as if filament had landed there. A still of the empty plate at the same height tells the
two apart: filament is brighter than the plate ever gets.

The library keeps a half-size gray copy of each still. Between two heights, the brighter
of the two counts, and each is also moved to where the plate is now, through the camera's
model: near the nozzle, where the bed wasn't photographed, that is all there is to go by.
The camera's exposure doubles as the bed goes down, so stills are scaled to each other by
the chamber's walls, where the bed never shows and the toolhead isn't in the way.

Each type of plate needs its own library. A job's G-code names the type it was sliced for.
"""
import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage as ndi

import toolhead
from camera import Camera

FOLDER = Path.home() / ".local" / "share" / "3d-print-monitor" / "plates"
PLATE, RIM = 256.0, 12.0  # mm: the printable area's sides, and what else moves with it
GLITTER = 1.5  # px, at half size: smooths the plate's specks, which change with height
WALLS = 1000  # px, at half size, that tell the exposure, at least
AROUND = 3  # px, at half size: the camera's model and the plate's place are a little off
DARK, BRIGHT = 25.0, 230.0  # gray levels: what is useful for the exposure is between


def file_for(plate, folder=FOLDER):
    """Where the library for a type of plate is kept."""
    return Path(folder).expanduser() / (re.sub(r"\W+", "-", plate.strip().lower()) + ".npz")


def half(a):
    """A picture (h, w, 3) at half size, in gray."""
    g = a.mean(-1)
    return (g[::2, ::2] + g[1::2, ::2] + g[::2, 1::2] + g[1::2, 1::2]) / 4


class EmptyPlate:
    def __init__(self, cam, z, px, walls):
        """z: the bed's heights, mm below the nozzle; px: a still for each; walls: the
        pixels to tell the exposure by."""
        self.cam, self.z, self.px, self.walls = cam, z, px, walls
        self.usual = np.median(px[:, walls], axis=0).astype(np.float32)
        self.exposures = np.median(px[:, walls] / self.usual, axis=1)
        h, w = px.shape[1:]
        v, u = np.mgrid[0:h, 0:w]
        self.rays = cam.rays(2 * u + 1.0, 2 * v + 1.0)
        self._brightest = None, None

    @classmethod
    def build(cls, folder, cam, lib):
        """From a run of calibrate.py heights. lib: the toolhead.Library."""
        rows = [json.loads(line) for line in open(Path(folder) / "log.jsonl")]
        rows.sort(key=lambda r: r["z"])
        stills = [Image.open(Path(folder) / r["file"]).convert("RGB") for r in rows]
        px = np.stack([half(np.asarray(im, np.float32)) for im in stills])
        # The toolhead is parked in the same place throughout.
        head = lib.masks[lib.locate(stills[len(stills) // 2])[0]]
        free = lib.upper & ~ndi.binary_dilation(head, iterations=2)
        walls = np.asarray(Image.fromarray(free).resize(px.shape[:0:-1], Image.NEAREST))
        usual = np.median(px, axis=0)
        walls = walls & (usual > DARK) & (usual < BRIGHT)
        return cls(cam, np.array([r["z"] for r in rows], float), px.round().astype(np.uint8), walls)

    def save(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(path, z=self.z, px=self.px, walls=self.walls)

    @classmethod
    def load(cls, path, cam):
        z = np.load(path)
        return cls(cam, z["z"], z["px"], z["walls"])

    @classmethod
    def of_job(cls, job, folder=FOLDER):
        """The library for a job's plate, or None if there is none."""
        path = file_for(job.tp.settings.get("curr_bed_type", ""), folder)
        return cls.load(path, job.cam) if path.exists() else None

    def brightest(self, h):
        """The most that each pixel can show of the empty scene with the bed h mm below
        the nozzle, at the library's usual exposure."""
        if self._brightest[0] != h:
            far = (-h - self.cam.z) / np.minimum(self.rays[..., 2], -1e-6)
            xy = np.array([self.cam.x, self.cam.y]) + far[..., None] * self.rays[..., :2]
            on = ((self.rays[..., 2] < -1e-4) & (xy > -RIM).all(-1)
                  & (xy < PLATE + RIM).all(-1))
            i = int(np.clip(np.searchsorted(self.z, h), 1, len(self.z) - 1))
            out = np.zeros(on.shape, np.float32)
            for k in (i - 1, i):
                a = ndi.gaussian_filter(self.px[k] / np.float32(self.exposures[k]), GLITTER)
                u, v, depth = self.cam.project(np.c_[xy[on], np.full(on.sum(), -self.z[k])])
                moved = ndi.map_coordinates(a, [v / 2 - 0.5, u / 2 - 0.5], order=1,
                                            mode="constant")
                out = np.maximum(out, a)
                out[on] = np.maximum(out[on], np.where(depth > 1, moved, 0))
            self._brightest = h, ndi.maximum_filter(out, 2 * AROUND + 1)
        return self._brightest[1]

    def limit(self, a, h, hidden):
        """The most that each pixel of a picture (h, w, 3) can show of the empty scene, or
        None if the toolhead hides nearly all of the walls. hidden: the pixels that the
        toolhead may cover."""
        free = ~hidden[::2, ::2][self.walls]
        if free.sum() < WALLS:
            return None
        exposure = np.median(half(a)[self.walls][free] / self.usual[free])
        return np.repeat(np.repeat(self.brightest(h) * exposure, 2, 0), 2, 1)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("heights", help="the folder of stills of the empty plate")
    ap.add_argument("--type", required=True,
                    help="the plate's type, as the slicer's G-code has it (curr_bed_type)")
    ap.add_argument("--camera", default=str(Path.home() / ".config/3d-print-monitor/camera.json"))
    ap.add_argument("--toolhead", default=str(toolhead.LIBRARY),
                    help="the toolhead library (toolhead.py build)")
    ap.add_argument("--folder", default=str(FOLDER), help="where the libraries are kept")
    args = ap.parse_args()
    made = EmptyPlate.build(args.heights, Camera.load(args.camera),
                            toolhead.Library.load(args.toolhead))
    path = file_for(args.type, args.folder)
    made.save(path)
    print(f"{len(made.z)} heights, {made.z[0]:g} to {made.z[-1]:g} mm; wrote {path}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
