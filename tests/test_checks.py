"""Tests of the checks that need no AI, on a made-up print: two square columns, drawn by the
renderer itself over a speckled plate. Run with

    .venv/bin/python -m unittest discover tests
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import empty_plate  # noqa: E402
import moves  # noqa: E402
import out_of_place  # noqa: E402
import part_check  # noqa: E402
import toolpath  # noqa: E402
from camera import Camera  # noqa: E402
from checks import Checks  # noqa: E402
from job import Job  # noqa: E402

LAYERS, HEIGHT = 120, 0.2
PARTS = {11: ("tower.stl", 100, 120), 12: ("post.stl", 160, 110)}


def gcode(side=16.0):
    out = ["G90", "M83"]
    for n in range(1, LAYERS + 1):
        z = n * HEIGHT
        out += [f"; Z_HEIGHT: {z:.2f}", f"; layer num/total_layer_count: {n}/{LAYERS}",
                "M204 S5000", f"G1 Z{z:.2f} F600"]
        for label, (name, x, y) in PARTS.items():
            a, b = x - side / 2, y - side / 2
            out += [f"; printing object {name} id:{label} copy 0",
                    f"; start printing object, unique label id: {label}",
                    "; FEATURE: Outer wall", "; LINE_WIDTH: 0.42", "; LAYER_HEIGHT: 0.2",
                    f"G1 X{a} Y{b} F30000", f"G1 X{a + side} Y{b} E0.5 F6000",
                    f"G1 X{a + side} Y{b + side} E0.5", f"G1 X{a} Y{b + side} E0.5",
                    f"G1 X{a} Y{b} E0.5",
                    f"; stop printing object, unique label id: {label}"]
    return "\n".join(out) + "\n"


class ChecksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = gcode()
        cls.job = Job(cls.text, Camera.load(ROOT / "cameras" / "p1s.json"))
        cls.shape = cls.job.cam.height, cls.job.cam.width
        cls.open = np.zeros(cls.shape, bool)  # no toolhead in the way

    def setUp(self):
        self.rng = np.random.default_rng(1)

    def still(self, layer, gone=(), strand=False):
        """A picture of the print once a layer is done."""
        a = np.full((*self.shape, 3), (70, 62, 50), float)
        a[self.job.body(layer, gone)] = (215, 220, 230)
        if strand:
            a[500:504, 600:740] = (215, 220, 230)
        a += self.rng.normal(0, 4, self.shape)[..., None]
        return Image.fromarray(a.clip(0, 255).astype(np.uint8))

    def checks(self, plate=None):
        """Checks with no toolhead library, and the toolhead never in the way."""
        c = Checks(self.job, SimpleNamespace(pos=np.zeros((1, 2)), zone_px=np.zeros((1, 4))),
                   plate)
        c.toolhead = lambda *a: self.open
        return c

    def test_objects_are_read_by_name(self):
        tp = toolpath.parse(self.text)
        self.assertEqual(tp.objects, {11: "tower", 12: "post"})
        self.assertEqual(set(np.unique(tp.obj)), set((11, 12)))

    def test_copies_are_numbered(self):
        self.assertEqual(toolpath.plain_names({1: "a.stl", 2: "a.stl", 3: "b"}),
                         {1: "a", 2: "a 2", 3: "b"})

    def test_a_layer_takes_as_long_as_its_moves(self):
        m = moves.Moves(self.text).layer(50)
        xy, reached = moves.in_time(m)
        # Eight walls of 16 mm at 100 mm/s are 1.28 s; corners and travels add to that.
        self.assertTrue(1.28 < reached[-1] < 2.2, reached[-1])
        self.assertTrue((np.diff(reached) >= 0).all())
        self.assertLess(abs(len(xy) * moves.DT - reached[-1]), 0.05)

    def test_a_skipped_object_takes_no_time(self):
        path = moves.Moves(self.text)
        whole, one = (moves.in_time(path.layer(50, s))[1][-1] for s in ((), (12,)))
        self.assertLess(one, 0.7 * whole)

    def test_a_missing_part_scores_low(self):
        layer = 100
        good = part_check.score(self.job, layer, self.still(layer), self.open)
        bad = part_check.score(self.job, layer, self.still(layer, ["post"]), self.open)
        self.assertGreater(min(good.values()), 0.9)
        self.assertGreater(bad["tower"], 0.9)
        self.assertLess(bad["post"], 0.2)

    def test_nothing_hidden_is_scored(self):
        s = part_check.score(self.job, 100, self.still(100), ~self.open)
        self.assertEqual(s, {"tower": None, "post": None})

    def test_a_fallen_part_is_reported_once(self):
        c, found = self.checks(), []
        for i in range(30):
            gone = ["post"] if i >= 12 else []
            look = c.add(self.still(99 + i // 10, gone), i, 100 + i // 10, "running", "printing")
            found += [(i, n) for n in look.failed]
        self.assertEqual([n for _, n in found], ["post"])
        self.assertLessEqual(found[0][0], 12 + part_check.WINDOW)

    def test_a_strand_is_reported_and_a_clean_print_is_not(self):
        for strand in (False, True):
            c, found = self.checks(), []
            for i in range(30):
                look = c.add(self.still(99, strand=strand and i >= 12), i, 100, "running",
                             "printing")
                found += [look] * look.strange
            self.assertEqual(len(found), int(strand))
            if strand:
                where = np.zeros(self.shape, bool)
                where[496:508, 594:746] = True
                self.assertGreater(found[0].marks[501:503, 605:735].mean(), 0.9)
                self.assertFalse((found[0].marks & ~where).any())

    def bright_still(self, shaded, strand, exposure=1.0):
        """A picture of the print on a bright plate, with walls above it that the bed
        never hides, part of the plate in shadow or not, and a strand there or not."""
        a = np.full((*self.shape, 3), 150.0)
        a[:100] = 100
        a[self.job.body(99)] = 225
        if shaded:
            a[460:560, 560:760] *= 0.55
        if strand:
            a[500:504, 600:740] = 225
        a = a * exposure + self.rng.normal(0, 4, self.shape)[..., None]
        return Image.fromarray(a.clip(0, 255).astype(np.uint8))

    def bright_plate(self):
        """The bright plate's library, from stills exposed differently at each height."""
        a = np.full((self.shape[0] // 2, self.shape[1] // 2), 150.0)
        a[:50] = 100
        walls = np.zeros(a.shape, bool)
        walls[5:45] = True
        px = np.stack([a * k for k in (0.5, 0.8, 1.0)]).astype(np.uint8)
        return empty_plate.EmptyPlate(self.job.cam, np.array([8.0, 20.0, 60.0]), px, walls)

    def test_plate_out_of_a_shadow_is_told_from_a_strand(self):
        # (empty plate's stills, a strand, the camera's exposure): reports
        for known, strand, exposure, reports in ((False, False, 1.0, 1), (True, False, 1.0, 0),
                                                 (True, False, 0.6, 0), (True, True, 1.0, 1),
                                                 (True, True, 0.6, 1)):
            c, found = self.checks(self.bright_plate() if known else None), []
            for i in range(40):
                still = self.bright_still(i < 20, strand and i >= 20, exposure)
                look = c.add(still, i, 100, "running", "printing")
                found += [look] * look.strange
            with self.subTest(known=known, strand=strand, exposure=exposure):
                self.assertEqual(len(found), reports)
                if strand:
                    self.assertGreater(found[0].marks[501:503, 605:735].mean(), 0.9)

    def test_a_plate_is_found_by_its_type(self):
        job = SimpleNamespace(cam=self.job.cam, tp=SimpleNamespace(
            settings={"curr_bed_type": "Textured PEI Plate"}))
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(empty_plate.EmptyPlate.of_job(job, folder))
            made = self.bright_plate()
            made.save(empty_plate.file_for("Textured PEI Plate", folder))
            found = empty_plate.EmptyPlate.of_job(job, folder)
            self.assertTrue((found.px == made.px).all() and (found.walls == made.walls).all())
            job.tp.settings["curr_bed_type"] = "Cool Plate"
            self.assertIsNone(empty_plate.EmptyPlate.of_job(job, folder))
            self.assertIsNone(empty_plate.EmptyPlate.of_job(self.job, folder))

    def test_no_judging_around_a_pause(self):
        c, clean = self.checks(), self.still(99)
        self.assertIsNotNone(c.add(clean, 0, 100, "running", "printing"))
        self.assertIsNone(c.add(clean, 1, 100, "pause", "printing"))
        self.assertIsNone(c.add(clean, 2, 100, "running", "heating"))
        self.assertIsNone(c.add(clean, 3, 100, "running", "printing"))
        self.assertIsNotNone(c.add(self.still(100), 4, 101, "running", "printing"))

    def test_small_patches_are_dropped(self):
        held = np.zeros((50, 80), bool)
        held[10:13, 10:13] = held[30:34, 20:50] = True
        out = out_of_place.patches(held)
        self.assertFalse(out[:20].any())
        self.assertTrue(out[30:34, 20:50].all())


if __name__ == "__main__":
    unittest.main()
