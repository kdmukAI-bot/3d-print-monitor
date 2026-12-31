"""Tests of the camera on a printer whose bed slides: a made-up print, photographed with the
bed parked by a camera on the frame and by one on the gantry. Run with

    .venv/bin/python -m unittest discover tests
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage as ndi

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import compare  # noqa: E402
import parked  # noqa: E402
import render_layer  # noqa: E402
import toolpath  # noqa: E402
from camera import Camera  # noqa: E402

LAYERS, HEIGHT = 50, 1.0  # thick layers, so that the fit has few points to go through
STILLS = 15, 30, 50


def gcode(y=128, picture=True):
    """An L-shaped tower, which looks different from every side, with the A1 profile's
    time-lapse moves partway through each layer."""
    corners = [(100, 100), (160, 100), (160, 120), (125, 120), (125, 150), (100, 150)]
    out = ["; printer_structure = i3", "G90", "M83"]
    for n in range(1, LAYERS + 1):
        z = n * HEIGHT
        out += [f"; Z_HEIGHT: {z:.2f}", f"; layer num/total_layer_count: {n}/{LAYERS}",
                f"G1 Z{z:.2f} F600", "; FEATURE: Outer wall", "; LINE_WIDTH: 0.42",
                f"; LAYER_HEIGHT: {HEIGHT}", f"G1 X{corners[0][0]} Y{corners[0][1]} F30000"]
        for i, (cx, cy) in enumerate(corners[1:] + corners[:1]):
            out += [f"G1 X{cx} Y{cy} E0.5 F6000"]
            if i == 2 and picture:
                out += [f"G1 Z{z + 0.4:.2f}", f"G1 X0 Y{y} F18000 ; move to safe pos",
                        "G1 X-48.2 F3000 ; move to safe pos", "M400", "M971 S11 C11 O0",
                        "G1 X0 F18000", "G0 X261 Y250 F20000", f"G1 X{cx} Y{cy}",
                        f"G1 Z{z:.2f}"]
    return "\n".join(out + ["M971 S11 C11 O0"]) + "\n"


def camera(mount):
    """A camera at the front left. Its height counts from the plate on the frame, and from
    the nozzle on the gantry."""
    return Camera(x=-60, y=-190, z=110 if mount == "frame" else 40, yaw=38, pitch=18, roll=1,
                  f=900, u0=640, v0=360, k1=0.02, mount=mount)


class ParkedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = gcode()
        cls.tp, cls.parks = toolpath.parse(cls.text), parked.parks(cls.text)

    def view(self, cam, layer):
        return cam.parked(self.parks[layer], self.tp.nozzle_z(layer))

    def still(self, cam, layer):
        pts, normals, _ = render_layer.surface_points(self.tp, layer, first=1)
        _, covered, _ = render_layer.render(self.view(cam, layer), pts, normals,
                                            np.full((len(pts), 3), 200.0))
        a = np.full((*covered.shape, 3), (70, 62, 50), float)
        a[ndi.binary_fill_holes(ndi.binary_closing(covered, iterations=6))] = (215, 220, 230)
        a += np.random.default_rng(layer).normal(0, 4, covered.shape)[..., None]
        return Image.fromarray(a.clip(0, 255).astype(np.uint8))

    def test_the_bed_is_where_the_picture_is_taken(self):
        self.assertTrue(parked.slides(self.text))
        self.assertEqual(sorted(self.parks), list(range(1, LAYERS + 1)))
        self.assertEqual(self.parks[40], parked.Park(-48.2, 128.0, 40.4))
        self.assertEqual(parked.parks(gcode(picture=False)),
                         {LAYERS: parked.Park(100.0, 100.0, 50.0)})  # only the end's picture

    def test_the_part_moves_with_the_bed(self):
        """The same corner of the part, from the same camera, with the bed in two places
        and at two heights."""
        point = np.array([[100.0, 100.0, 5.0]])  # Z from the plate
        for mount in ("frame", "gantry"):
            cam = camera(mount)

            def seen(y, z):
                return np.array(cam.parked(parked.Park(0, y, z), z).project(point - [0, 0, z]))

            def expected(y, z):  # in the frame's own coordinates, with the point carried
                fixed = camera(mount)
                fixed.mount, rise = "", z if mount == "gantry" else 0
                return np.array(fixed.project(point - [0, y, rise]))

            for y, z in ((128, 20), (60, 20), (128, 45)):
                np.testing.assert_allclose(seen(y, z), expected(y, z), atol=1e-6)
            moved = np.abs(seen(128, 45) - seen(128, 20)).max()
            self.assertEqual(moved > 1, mount == "gantry")

    def test_the_fit_finds_the_camera_and_what_it_is_fixed_to(self):
        for mount in ("frame", "gantry"):
            with self.subTest(mount), tempfile.TemporaryDirectory() as d:
                d, true = Path(d), camera(mount)
                (d / "job.gcode").write_text(self.text)
                stills = []
                for n in STILLS:
                    self.still(true, n).save(d / f"{n}.png")
                    stills += ["--still", f"{d / f'{n}.png'}:{n}"]
                run = subprocess.run([sys.executable, ROOT / "fit_camera.py", d / "job.gcode",
                                      *stills, "-o", d / "camera.json", "--near",
                                      "-20", "-230", "80"],
                                     capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                with self.assertRaises(ValueError):  # nothing else can use it yet
                    Camera.load(d / "camera.json")
                got = Camera.load(d / "camera.json", sliding=True)
                self.assertEqual(got.mount, mount, run.stdout)
                # A layer that wasn't fitted: its outline is found, and not where it isn't.
                self.still(true, 40).save(d / "good.png")
                good, bad = (compare.score(self.tp, self.view(got, 40), d / "good.png", 40,
                                           shift=s)[0] for s in ((0, 0), (12, 0)))
                self.assertGreater(good, 0.95)
                self.assertLess(bad, 0.6)


if __name__ == "__main__":
    unittest.main()
