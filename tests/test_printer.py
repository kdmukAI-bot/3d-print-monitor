"""Tests of the connection to the printer, against a stand-in. Run with

    .venv/bin/python -m unittest discover tests
"""
import io
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import printer  # noqa: E402
import stand_in  # noqa: E402

STATE = dict(gcode_state="RUNNING", stg_cur=0, layer_num=7, total_layer_num=120,
             subtask_name="Two posts", gcode_file="", print_error=0, hms=[], s_obj=[],
             fun="0")


def job(layers=120):
    """A sliced file, as the slicer sends it."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Metadata/plate_1.png", b"no plate")
        z.writestr("Metadata/plate_2.png", b"the plate")
        z.writestr("Metadata/plate_2.gcode", f"; total layer number: {layers}\nG28\n")
        z.writestr("Metadata/slice_info.config",
                   '<config><plate><object identify_id="11" name="tower.stl" skipped="false"/>'
                   '<object identify_id="12" name="post.stl" skipped="false"/></plate></config>')
    return out.getvalue()


JOB = job()


def until(test, seconds=5):
    end = time.monotonic() + seconds
    while not test() and time.monotonic() < end:
        time.sleep(0.02)
    return test()


class ReportDetailsTest(unittest.TestCase):
    def setUp(self):
        self.printer = printer.Printer("printer", "serial", "code")
        self.reports = printer.Reports(self.printer)
        self.printer.connected = lambda: self.reports if self.reports.up.is_set() else None

    def report(self, **fields):
        self.reports.take(dict(print=dict(command="push_status", **fields)))

    def test_partial_ams_updates_preserve_other_units_and_trays(self):
        self.report(gcode_state="RUNNING", stg_cur=2, bed_temper=48, bed_target_temper=60,
                    nozzle_temper=23, nozzle_target_temper=0, ams=dict(
                        ams_exist_bits="3", tray_exist_bits="13", tray_now="0", ams=[
                            dict(id="0", humidity="4", temp="27.2", tray=[
                                dict(id="0", tray_type="PLA", tray_color="FF0000FF", remain=65),
                                dict(id="1", tray_type="PETG")]),
                            dict(id="1", humidity_raw="32", temp="24", tray=[dict(id="0")])]))
        self.report(ams=dict(ams=[dict(id="0", temp="28", tray=[dict(id="0", remain=60)])]))
        s = self.printer.state()
        self.assertEqual((s["stage"], s["bed"], s["bed_target"], s["nozzle_target"]),
                         ("2", 48, 60, 0))
        self.assertEqual(s["ams"], [dict(id=0, temperature=28, humidity=None, humidity_level=4),
                                    dict(id=1, temperature=24, humidity=32, humidity_level=None)])
        self.assertEqual(s["filament"], dict(source="AMS 1, slot 1", material="PLA",
                                             color="#FF0000", remaining=60))
        self.report(ams=dict(tray_now="1"))
        self.assertEqual(self.printer.state()["filament"]["material"], "PETG")
        self.report(ams=dict(tray_exist_bits="11"))
        self.report(ams=dict(tray_exist_bits="13", tray_now="1"))
        self.assertIsNone(self.printer.state()["filament"]["material"])
        self.report(ams=dict(ams_exist_bits="1"))
        self.assertEqual(len(self.printer.state()["ams"]), 1)

    def test_unavailable_values_external_spool_and_disconnect(self):
        self.report(gcode_state="PAUSE", stg_cur=6, bed_temper=None, nozzle_temper="invalid",
                    cooling_fan_speed="0", big_fan1_speed="15", wifi_signal="-55dBm",
                    ams=dict(tray_now="254", ams=[dict(id="0", temp="-1", humidity="0",
                                                       humidity_raw="-1")]),
                    vt_tray=dict(tray_type="PETG", tray_color="invalid", remain=-1))
        s = self.printer.state()
        self.assertIsNone(s["bed"])
        self.assertIsNone(s["nozzle"])
        self.assertEqual(s["fans"]["part"], 0)
        self.assertEqual(s["fans"]["auxiliary"], 15)
        self.assertEqual(s["filament"], dict(source="External spool", material="PETG",
                                             color=None, remaining=None))
        self.assertEqual(s["ams"][0]["humidity_level"], None)
        self.report(ams=dict(tray_now="255", ams=[]))
        self.assertIsNone(self.printer.state()["filament"])
        self.assertEqual(self.printer.state()["ams"], [])
        self.reports.lost()
        s = self.printer.state()
        self.assertIsNone(s["status"])
        self.assertIsNone(s["bed_target"])
        self.assertEqual(s["ams"], [])
        self.assertIsNone(s["filament"])


class PrinterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.ca, cls.crt, cls.key = stand_in.certificate(cls.folder.name)
        cls.retry, printer.RETRY = printer.RETRY, (0.1, 0.2)
        cls.first, printer.FIRST = printer.FIRST, 2

    @classmethod
    def tearDownClass(cls):
        printer.RETRY, printer.FIRST = cls.retry, cls.first
        cls.folder.cleanup()

    def setUp(self):
        self.count = 0
        self.there = stand_in.StandIn(self.crt, self.key, STATE, self.still,
                                      {"/Two_posts.gcode.3mf": JOB})
        self.printer = self.reach()

    def still(self):
        self.count += 1
        return b"\xff\xd8" + str(self.count // 3).encode() + b"\xff\xd9"

    def reach(self, serial=stand_in.SERIAL, code=stand_in.CODE):
        path = Path(self.folder.name) / "code"
        path.write_text(code + "\n")
        p = printer.Printer("127.0.0.1", serial, path, self.ca, self.there.ports)
        self.addCleanup(p.close)
        return p

    def test_state(self):
        s = self.printer.state()
        self.assertEqual((s["status"], s["stage"], s["layer"], s["layers"], s["task"]),
                         ("running", "printing", 7, 120, "Two posts"))
        self.assertEqual((s["skipped"], s["error"], s["health"], s["signed"]),
                         ([], "", "", False))

    def test_changes_are_added_to_what_is_known(self):
        self.printer.state()
        self.there.change(layer_num=8, s_obj=[12])
        self.assertTrue(until(lambda: self.printer.state()["layer"] == 8))
        s = self.printer.state()
        self.assertEqual((s["status"], s["layers"], s["skipped"]), ("running", 120, [12]))

    def test_ams_partial_updates_over_mqtt(self):
        self.there.state["ams"] = dict(tray_now="0", ams=[
            dict(id="0", temp="25", humidity="4", tray=[dict(id="0", tray_type="PLA")])])
        self.assertEqual(self.printer.state()["filament"]["material"], "PLA")
        self.there.tell(dict(print=dict(command="push_status",
                                        ams=dict(ams=[dict(id="0", temp="26")]))))
        self.assertTrue(until(lambda: self.printer.state()["ams"][0]["temperature"] == 26))
        self.assertEqual(self.printer.state()["filament"]["material"], "PLA")

    def test_the_stage_at_rest_is_idle(self):
        self.there.state.update(gcode_state="FINISH", stg_cur=255)
        self.assertEqual(self.printer.state()["stage"], "idle")
        self.there.change(gcode_state="FAILED", stg_cur=0)
        self.assertTrue(until(lambda: self.printer.state()["status"] == "failed"))
        self.assertEqual(self.printer.state()["stage"], "idle")

    def test_errors_and_health(self):
        self.there.state.update(print_error=0x07008006, hms=[
            dict(attr=0x03000100, code=0x00010007), dict(attr=0x05000400, code=0x00040001)])
        s = self.printer.state()
        self.assertEqual(s["health"], "0300-0100-0001-0007")  # the other is for information
        self.assertEqual(s["error"], "")  # not until it has lasted
        self.printer.reports.state["error_since"] -= printer.LASTS
        self.assertEqual(self.printer.state()["error"], "0700-8006")

    def test_signed_commands(self):
        self.there.state.update(fun="20000000")
        self.assertTrue(self.printer.state()["signed"])

    def test_it_comes_back_after_the_printer_was_off(self):
        self.assertEqual(self.printer.state()["status"], "running")
        self.there.on = False
        self.there.drop()
        self.assertTrue(until(lambda: self.printer.state()["status"] is None))
        self.there.on = True
        self.assertTrue(until(lambda: self.printer.state()["status"] == "running"))

    def test_a_wrong_access_code(self):
        p = self.reach(code="00000000")
        self.assertIsNone(p.state()["status"])
        self.assertIn("access code", p.why())
        self.assertIsNone(p.still())

    def test_another_printer_is_not_sent_the_code(self):
        p = self.reach(serial="01P00A999999999")
        self.assertIsNone(p.state()["status"])
        self.assertIn("serial number", p.why())

    def test_an_unknown_certificate(self):
        p = self.reach()
        p.ca = printer.CA
        self.assertIsNone(p.state()["status"])
        self.assertIn("certificate", p.why())

    def test_stills(self):
        a = self.printer.still()
        self.assertEqual(a[:2], b"\xff\xd8")
        self.assertTrue(until(lambda: self.printer.still() != a))

    def test_the_job(self):
        self.assertEqual(self.printer.job(), JOB)
        self.assertEqual(self.printer.cover(), b"the plate")
        self.assertEqual(self.printer.names(), {11: "tower.stl", 12: "post.stl"})

    def test_an_older_job_with_the_same_name_is_passed_over(self):
        self.there.files.update({"/Two posts.gcode.3mf": job(90), "/cache/Two posts.3mf": job()})
        self.assertEqual(printer.layers_in(self.printer.job()), 120)
        self.there.files.clear()
        self.printer._job = None, None
        with self.assertRaises(ValueError):
            self.printer.job()

    def test_a_turned_down_download_can_be_tried_again(self):
        self.there.busy = 1
        with self.assertRaisesRegex(OSError, "425"):  # which the callers catch
            self.printer.job()
        self.assertEqual(self.printer.job(), JOB)

    def test_pause(self):
        self.printer.pause()
        self.assertEqual([m["print"]["command"] for m in self.there.heard], ["pause"])
        self.there.refuse = True
        with self.assertRaises(printer.Refused):
            self.printer.pause()

    def test_a_line_of_gcode(self):
        self.printer.send("G1 X10 F600")
        self.assertTrue(until(lambda: self.there.heard))
        self.assertEqual(self.there.heard[0]["print"]["param"], "G1 X10 F600\n")


if __name__ == "__main__":
    unittest.main()
