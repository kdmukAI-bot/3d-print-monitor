"""Tests of the live page: when it draws, what it counts as out of date, what it serves,
and the drawing itself on the made-up print of test_checks.py. Run with

    .venv/bin/python -m unittest discover tests
"""
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import live_page  # noqa: E402


class Printer:
    """Stands in for printer.Printer."""

    def __init__(self):
        self.now = dict(status="running", stage="printing", layer=6, layers=120, task="Two posts",
                        skipped=[], error="", health="", signed=False, percent=5, remaining=90)

    def state(self):
        return dict(self.now)

    def still(self):
        return b"\xff\xd8 a still \xff\xd9"


class PageTest(unittest.TestCase):
    def setUp(self):
        self.printer, self.logged = Printer(), []
        self.page = live_page.Page("127.0.0.1", 0, self.printer, self.logged.append, "/tmp")
        self.t = time.time()
        self.started = False

    def tearDown(self):
        if self.started:
            self.page.server.shutdown()
        self.page.server.server_close()

    def begin(self):
        self.page.begin("G-code", "Two posts", ["tower", "post"], {11: "tower", 12: "post"},
                        "camera.json", "library.npz", 6)

    def still(self, seconds, layer=6, printing=True):
        self.page.still(self.t + seconds, f"still {seconds}".encode(), layer, "running",
                        "printing" if printing else "2", [])

    def test_nothing_is_drawn_while_no_one_watches(self):
        self.begin()
        # The start's view is drawn whether or not anyone watches.
        self.assertEqual(self.page.wanted(), dict(kind="start", layer=6))
        self.page.take(self.page.wanted(), dict(synthetic=b"view", time=self.t, layer=6))
        self.still(0)
        self.assertIsNone(self.page.wanted())
        self.page.seen = time.monotonic()  # the page asked
        request = self.page.wanted()
        self.assertEqual(request["kind"], "draw")
        self.assertEqual([s["jpeg"] for s in request["stills"]], [b"still 0"])
        self.page.seen -= live_page.WATCHING + 1  # and hasn't for a while
        self.assertIsNone(self.page.wanted())

    def test_only_new_printing_stills_are_sent(self):
        self.begin()
        self.page.start_view = None
        self.page.seen = time.monotonic()
        self.still(0, printing=False)  # heating, say
        self.assertIsNone(self.page.wanted())
        self.still(1)
        self.still(2)
        request = self.page.wanted()
        self.assertEqual([s["jpeg"] for s in request["stills"]], [b"still 1", b"still 2"])
        self.page.take(request, dict(synthetic=b"s", composite=b"c", time=self.t + 2, layer=6))
        self.assertIsNone(self.page.wanted())
        self.still(3)
        self.assertEqual([s["jpeg"] for s in self.page.wanted()["stills"]], [b"still 3"])

    def test_the_last_judged_still_stands_in_until_this_one_is(self):
        self.begin()
        self.page.start_view = None
        self.page.seen = time.monotonic()
        self.still(0)
        self.page.judged(self.t, dict(scores=dict(tower=1.0), gone=[], marks=None))
        self.still(1)
        look = self.page.wanted()["look"]
        self.assertEqual(look["scores"], dict(tower=1.0))
        self.assertEqual((look["time"], look["layer"]), (self.t + 1, 6))

    def test_after_a_pause_nothing_is_drawn_until_the_next_layer(self):
        self.begin()
        self.page.start_view = None
        self.page.seen = time.monotonic()
        self.still(0)
        self.page.judged(self.t, dict(scores=dict(tower=1.0), gone=["post"], marks=b"\x80",
                                      marked=True))
        self.page.take(self.page.wanted(), dict(synthetic=b"s", composite=b"c", time=self.t,
                                                layer=6))
        self.page.still(self.t + 5, b"paused", 6, "pause", "printing", [])
        # Running again, but the bed is still low while the nozzle heats.
        self.still(60)
        self.assertIsNone(self.page.wanted())
        self.assertFalse(self.page.status()["pictures"]["composite"]["late"])
        self.still(70, layer=7)
        request = self.page.wanted()
        self.assertEqual([s["jpeg"] for s in request["stills"]], [b"still 70"])
        # What was marked before the pause may have been taken away; the rest stands.
        self.assertIsNone(request["look"]["marks"])
        self.assertEqual(request["look"]["gone"], ["post"])

    def test_at_the_end_the_last_still_is_drawn_once_more(self):
        self.begin()
        self.page.start_view = None
        self.still(0)
        self.page.end()
        request = self.page.wanted()  # no one watching
        self.assertEqual(request["kind"], "draw")
        self.page.take(request, dict(synthetic=b"s", composite=b"c", time=self.t, layer=6))
        self.assertIsNone(self.page.wanted())

    def test_out_of_date(self):
        self.begin()
        self.page.start_view = None
        late = lambda: self.page.status()["pictures"]["composite"]["late"]
        self.still(0)
        self.assertTrue(late())  # none yet
        self.page.take(self.page.wanted() or dict(kind="draw", stills=[dict(n=1)]),
                       dict(composite=b"c", time=self.t, layer=6))
        self.assertFalse(late())
        self.still(9)
        self.assertFalse(late())  # 9 s behind
        self.still(11)
        self.assertTrue(late())  # 11 s behind
        self.page.take(dict(kind="draw", stills=[dict(n=3)]), dict(composite=b"c", time=self.t + 11, layer=6))
        self.still(12, layer=7)
        self.assertTrue(late())  # from an earlier layer
        self.printer.now["status"] = "pause"
        self.assertFalse(late())  # nothing is being drawn

    def test_a_notice_while_the_checks_have_stopped(self):
        self.page.checks_stopped("no G-code for this print")
        self.assertIn("no G-code for this print", self.page.status()["why"])
        self.printer.now["status"] = "finish"  # only while the print lasts
        self.assertIsNone(self.page.status()["why"])
        self.printer.now["status"] = "running"
        self.page.checks_stopped(None)  # the next print's checks start
        self.assertIsNone(self.page.status()["why"])

    def test_preparing_a_new_job_does_not_show_the_previous_job(self):
        self.begin()
        self.page.look = dict(gone=["tower"], marked=True)
        self.page.composite = live_page.Picture(b"old", 1, self.t, 6)
        self.printer.now.update(task="Next print", stage="2", layer=0)
        status = self.page.status()
        self.assertEqual(status["task"], "Next print")
        self.assertIsNone(status["started"])
        self.assertEqual(status["parts"], [])
        self.assertFalse(status["out_of_place"])
        self.assertEqual(status["pictures"]["composite"]["n"], 0)
        self.assertFalse(status["drawing"])

    def test_it_serves_the_page_its_status_and_the_pictures(self):
        self.printer.now.update(stage="2", bed=48.0, bed_target=60.0,
                                ams=[dict(id=0, humidity=25.0)])
        self.page.start()
        self.started = True
        url = f"http://127.0.0.1:{self.page.server.server_address[1]}"
        self.assertIn(b"<html", urllib.request.urlopen(url + "/").read())
        self.assertFalse(self.page.watching)
        urllib.request.urlopen(url + "/status?watch=0").read()  # the status alone
        self.assertFalse(self.page.watching)
        status = json.loads(urllib.request.urlopen(url + "/status").read())
        self.assertTrue(self.page.watching)
        self.assertEqual(status["printer"]["layer"], 6)
        self.assertEqual((status["printer"]["stage"], status["printer"]["bed"],
                          status["printer"]["ams"][0]["humidity"]), ("2", 48.0, 25.0))
        self.assertEqual(status["pictures"]["composite"]["n"], 0)
        self.begin()
        self.still(0)
        self.assertEqual(urllib.request.urlopen(url + "/camera.jpg").read(), b"still 0")
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(url + "/composite.jpg")
        error.exception.close()
        self.page.event("Paused the P1S.")
        status = json.loads(urllib.request.urlopen(url + "/status").read())
        self.assertEqual(status["events"][0]["text"], "Paused the P1S.")
        self.assertEqual([p["state"] for p in status["parts"]], ["not judged yet"] * 2)


class LinkTest(unittest.TestCase):
    """The page's address in the message as a print starts."""

    def setUp(self):
        import monitor
        self.m = monitor
        for name in ("PAGE_SETTINGS", "PAGE", "TELEGRAM_TOKEN", "TELEGRAM_CHAT"):
            self.addCleanup(setattr, monitor, name, getattr(monitor, name))

    def test_the_link(self):
        self.m.PAGE_SETTINGS = dict(enabled=True, host="192.168.1.5", port=8000)
        self.assertEqual(self.m.page_link(), "http://192.168.1.5:8000/")
        self.m.PAGE_SETTINGS = dict(enabled=True, host="0.0.0.0")
        self.assertEqual(self.m.page_link(), f"http://{socket.gethostname()}:8765/")
        self.m.PAGE_SETTINGS = dict(enabled=True, host="0.0.0.0", link="http://printer-pc:8765/")
        self.assertEqual(self.m.page_link(), "http://printer-pc:8765/")

    def test_only_telegram_gets_the_link(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        self.m.TELEGRAM_TOKEN, self.m.TELEGRAM_CHAT = folder / "token", folder / "chat"
        self.m.TELEGRAM_TOKEN.write_text("token")
        self.m.TELEGRAM_CHAT.write_text("chat")
        self.m.PAGE = unittest.mock.Mock()
        with unittest.mock.patch.object(self.m.urllib.request, "urlopen") as urlopen:
            self.m.telegram("Watching a print.", link="http://printer-pc:8765/")
        sent = json.loads(urlopen.call_args.args[0].data)["text"]
        self.assertEqual(sent, "Watching a print. Live view: http://printer-pc:8765/")
        self.m.PAGE.event.assert_called_once_with("Watching a print.")


@unittest.skipUnless(shutil.which("node"), "Node.js is needed to test the page's JavaScript")
class PageScriptTest(unittest.TestCase):
    def test_stage_and_sensor_display(self):
        source = (ROOT / "live_page.html").read_text(encoding="utf-8")
        script = source.split("<script>", 1)[1].split("// The carousel", 1)[0]
        setup = """
const elements = {};
function element() {
  return { textContent: "", style: {}, hidden: false,
           replaceChildren() { this.textContent = ""; },
           append(...items) { this.textContent += items.filter(x => typeof x === "string").join(""); },
           setAttribute() {} };
}
const document = {
  querySelector(s) { return elements[s] ||= element(); },
  createElement() { return element(); }
};
"""
        check = """
const p = {status:"running", stage:"2", bed:48, bed_target:60, nozzle:32, nozzle_target:220,
  ams:[{id:0, temperature:27, humidity_level:4}, {id:1, humidity:35}],
  filament:{source:"AMS 1, slot 1", material:"PLA", color:"#FF0000", remaining:60},
  fans:{part:15, auxiliary:0}, speed:2, wifi:"-55dBm"};
const stages = [stageText(p), stageText({...p, status:"pause", stage:"6"}),
                stageText({...p, stage:"99"}), stageText({...p, stage:"printing"})];
readings(p);
const sensors = elements["#sensors"].textContent, filament = elements["#filament"].textContent;
const extra = elements["#extra"].textContent;
readings({ams:[]});
console.log(JSON.stringify({stages, sensors, filament, extra,
  cleared:elements["#sensors"].textContent, hidden:elements["#details"].hidden}));
"""
        result = subprocess.run(["node", "-e", setup + script + check], check=True,
                                capture_output=True, text=True, encoding="utf-8")
        actual = json.loads(result.stdout)
        self.assertEqual(actual["stages"], ["Heating bed", "Filament runout", "Stage 99", ""])
        self.assertIn("Bed 48 / 60 °C", actual["sensors"])
        self.assertIn("humidity level 4/5", actual["sensors"])
        self.assertIn("35% humidity", actual["sensors"])
        self.assertIn("PLA", actual["filament"])
        self.assertIn("about 60% remaining", actual["filament"])
        self.assertIn("Part fan 100%", actual["extra"])
        self.assertEqual(actual["cleared"], "")
        self.assertTrue(actual["hidden"])


class DrawingTest(unittest.TestCase):
    """The pictures, on the made-up print of test_checks.py. Needs gcc."""

    @classmethod
    def setUpClass(cls):
        import render_fast
        if render_fast.LIB is None:
            raise unittest.SkipTest(render_fast.ERROR)
        import numpy as np
        import composite
        import lighting
        import progress
        from camera import Camera
        from job import Job
        from test_checks import gcode
        render_fast.use(4)
        cls.np, cls.composite, cls.progress = np, composite, progress
        cls.job = Job(gcode(), Camera.load(ROOT / "cameras" / "p1s.json"))
        cls.drawing = composite.Drawing(cls.job, lighting.load()[0], 4)

    def look(self, layer, gone=()):
        from PIL import Image
        image = Image.new("RGB", (1280, 720), (70, 62, 50))
        info = dict(time=time.time(), layer=layer, scores=dict(tower=1.0, post=1.0), gone=list(gone),
                    skipped=[], marks=None)
        return self.composite.look_of(info, image, (720, 1280))

    def moment(self, layer):
        return 0.5, self.progress.Timeline(self.job.path, layer)

    def test_the_pictures(self):
        look = self.look(50)
        view = self.drawing.synthetic(look.layer, self.moment(50))
        self.assertEqual(view.size, (2560, 1440))
        page = self.drawing.page(look, self.moment(50))
        self.assertEqual(page.size, self.composite.SIZE)

    def test_a_failed_part_is_a_red_ghost(self):
        np = self.np
        red = lambda im: ((np.asarray(im)[..., 0] > 200) & (np.asarray(im)[..., 1] < 100)).sum()
        fine = red(self.drawing.xray(self.look(60), self.moment(60)))
        failed = red(self.drawing.xray(self.look(60, ["post"]), self.moment(60)))
        self.assertGreater(failed, fine + 500)

    def test_a_live_still_waits_for_no_layer(self):
        d = self.drawing
        d.close, d.now, d.ahead = self.composite.CLOSE, None, None
        first = d.at(80)
        self.assertEqual(first.layer, 80)
        self.assertIs(d.at(82), first)  # drawn with layer 80's, while 82's is worked out
        self.assertEqual(d.ahead[0], 82)
        d.ahead[1].join()
        self.assertEqual(d.at(82).layer, 82)
        d.close = 0
        self.assertEqual(d.at(90).layer, 90)  # not live: its own


if __name__ == "__main__":
    unittest.main()
