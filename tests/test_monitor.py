"""Tests of the monitor's watch loop, with the printer, the camera, and Telegram stood in
for. Run with

    .venv/bin/python -m unittest discover tests
"""
import argparse
import sys
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import monitor  # noqa: E402
import printer as protocol  # noqa: E402
from live_checks import Problem  # noqa: E402


class FinishStill:
    def __init__(self):
        self.jpeg, self.over = b"finish", threading.Event()

    def start(self):
        pass

    def join(self, timeout=None):
        pass


class Checks:
    """Stands in for live_checks.LiveChecks: finds the post down at once."""

    def __init__(self, problems, record):
        self.over = threading.Event()
        problems.put(Problem("part no longer standing where expected: post", b"alert", True))

    def working(self):
        return True


class WithoutAITest(unittest.TestCase):
    def test_the_checks_findings_go_out_as_found(self):
        states = iter([dict(status="running")] * 3 + [dict(status="finish")])
        sent, paused = [], []

        def printer():
            return dict(dict(stage="printing", layer=6, layers=120, task="Two posts", error="",
                             health="", signed=False), **next(states))

        def judge(*a, **k):
            raise AssertionError("the AI review was run")

        args = argparse.Namespace(every=600, model="sonnet", pause_after=2, part=None,
                                  record=None)
        with unittest.mock.patch.multiple(
                monitor, printer=printer, snapshot=lambda: b"still", save=lambda *a: None,
                telegram=lambda text, jpeg=None, link=None: sent.append(text),
                pause=lambda *a: paused.append(True) or 1.0, judge=judge, log=lambda text: None,
                FinishStill=FinishStill, start_checks=Checks, POLL=0.01,
                CHECKS=dict(enabled=True), PAGE=None):
            monitor.watch(args, None)
        self.assertTrue(sent[0].startswith(
            "Watching Two posts on the P1S: judged only by the checks without AI;"))
        self.assertEqual(sent[1], "Possible failure on Two posts: part no longer standing "
                         "where expected: post. It is on layer 6 of 120, about 5% of the way up.")
        self.assertEqual(paused, [True])  # a part that is down pauses at once
        self.assertEqual(sent[2], "Two posts finished on the P1S.")


class A1WatchTest(unittest.TestCase):
    """The A1 has only the AI review to judge a still. No device or agent is used."""

    def watch(self, results, *, signed=False, after=None, agent="cli", threshold=2,
              task="Brackets", drop_reply=False):
        args = argparse.Namespace(every=0, model="sonnet", pause_after=threshold, part=None,
                                  record=None)
        device = unittest.mock.Mock(ports=protocol.PORTS)
        if drop_reply:
            link = protocol.Reports(device)
            link.post = unittest.mock.Mock()  # sent, but the printer never answers
            device.pause.side_effect = lambda: link.ask(dict(command="pause", param=""))
        current = dict(status="running", stage="printing", layer=32, layers=120, task=task,
                       error="", health="", signed=signed)
        device.state.side_effect = lambda: dict(current)
        device.cover.return_value = None
        device.names.return_value = {}
        sent = []
        frames = iter([b"start"] + [None if s == "blind" else bytes([i])
                                   for i, s in enumerate(results)] + [b"finish"])
        steps = iter(["start", *results])

        def poll():
            step = next(steps, None)
            if step is None:
                current.update(status="finish")
            elif step == "switch":
                current.update(task="Replacement")
            elif step == "paused":
                current.update(status="pause")
            return dict(current)

        def judge(jpeg, *args):
            if after:
                current.update(after)
            return results[jpeg[0]], "test"

        with unittest.mock.patch.multiple(
                monitor, MODEL="A1", PRINTER=device, printer=poll, snapshot=lambda: next(frames),
                save=lambda *a: None, telegram=lambda text, *a: sent.append(text),
                judge=judge, log=lambda *a: None, skipped_note=lambda: "",
                FinishStill=FinishStill, POLL=0, CHECKS={}, PAGE=None):
            monitor.watch(args, agent)
        return device.pause.call_count, sent

    def test_only_clear_judgments_affect_the_problem_count(self):
        self.assertEqual(self.watch(["problem", "ok", "problem"])[0], 0)
        for interruption in ("unclear", "error", "blind"):
            with self.subTest(interruption):
                self.assertEqual(self.watch(["problem", interruption])[0], 0)
                self.assertEqual(self.watch(["problem", interruption, "problem"])[0], 1)
        count, sent = self.watch(["problem", "problem"])
        self.assertEqual(count, 1)
        self.assertIn("Sent a pause request to the A1.", sent)
        self.assertNotIn("The A1 reports that Brackets is paused.", sent)
        self.assertEqual(sent[-1], "Brackets finished on the A1.")
        self.assertEqual(self.watch(["problem", "problem"], threshold=0)[0], 0)

    def test_pause_is_confirmed_only_by_a_printer_report(self):
        count, sent = self.watch(["problem", "problem", "paused", "paused"])
        self.assertEqual(count, 1)
        self.assertEqual(sent.count("The A1 reports that Brackets is paused."), 1)
        self.assertLess(sent.index("Sent a pause request to the A1."),
                        sent.index("The A1 reports that Brackets is paused."))

    def test_no_confirmation_for_a_late_or_unanswered_request(self):
        with unittest.mock.patch.object(protocol, "REPLY", 0.01), \
                unittest.mock.patch.object(monitor, "PAUSE_TAKES", 0):
            count, sent = self.watch(["problem", "problem", "ok"], drop_reply=True)
        self.assertEqual(count, 1)
        self.assertIn("Sent a pause request to the A1.", sent)
        self.assertIn("Sent a pause, but the A1 still says that it is printing Brackets.", sent)
        self.assertNotIn("The A1 reports that Brackets is paused.", sent)
        _, sent = self.watch(["problem", "problem", "switch", "paused"])
        self.assertNotIn("The A1 reports that Brackets is paused.", sent)
        count, sent = self.watch(["problem", "paused"], threshold=1, after=dict(status="pause"))
        self.assertEqual(count, 0)
        self.assertNotIn("The A1 reports that Brackets is paused.", sent)

    def test_an_unnamed_print_can_still_be_paused(self):
        self.assertEqual(self.watch(["problem", "problem"], task="a print")[0], 1)

    def test_pause_rechecks_the_current_print(self):
        # The printer may have moved on while waiting for the review or sending an alert.
        for change in (dict(status="pause"), dict(status="finish"), dict(status=None),
                       dict(task="Next job"), dict(layer=1), dict(signed=True)):
            with self.subTest(change):
                self.assertEqual(self.watch(["problem"], after=change, threshold=1)[0], 0)
        self.assertEqual(self.watch(["problem"], signed=True, threshold=1)[0], 0)

    def test_new_job_between_checks_does_not_inherit_old_warnings(self):
        count, sent = self.watch(["problem", "switch", "problem"])
        self.assertEqual(count, 0)
        self.assertFalse(any("finished" in text for text in sent))

    def test_error_only_mode_does_not_promise_pauses(self):
        count, sent = self.watch([], agent=None)
        self.assertEqual(count, 0)
        self.assertIn("never pauses", sent[0])


class ModelTest(unittest.TestCase):
    def load(self, printer, more=""):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            path.write_text('[printer]\nhost = "h"\nserial = "s"\naccess_code_file = "a"\n'
                            f'{printer}\n[telegram]\ntoken_file = "t"\nchat_id_file = "c"\n{more}')
            names = ("PRINTER", "MODEL", "TELEGRAM_TOKEN", "TELEGRAM_CHAT", "CROP_TOP", "CHECKS",
                     "PAGE_SETTINGS")
            with unittest.mock.patch.multiple(monitor, **{n: getattr(monitor, n) for n in names}):
                monitor.load_config(path)
                return monitor.MODEL

    def test_a1_page_does_not_suggest_enabling_unsupported_checks(self):
        import live_page
        with unittest.mock.patch.multiple(monitor, MODEL="A1", PAGE=None, log=lambda *a: None,
                                          PAGE_SETTINGS=dict(enabled=True), CHECKS={}), \
                unittest.mock.patch.object(live_page, "Page") as page:
            monitor.start_page()
            self.assertIn("A1", page.return_value.why)
            self.assertFalse(page.call_args.args[-1])

    def test_a_p1s_unless_told(self):
        self.assertEqual(self.load(""), "P1S")
        self.assertEqual(self.load('model = "A1"'), "A1")

    def test_what_cannot_work_is_refused(self):
        self.load('model = "P1S"', "[checks]\nenabled = true")
        for args in ('model = "X9"',), ('model = "A1"', "[checks]\nenabled = true"):
            with self.assertRaises(SystemExit):
                self.load(*args)

    def test_the_ai_review_is_told_about_the_model(self):
        told = {}
        for model in monitor.SCENES:
            with unittest.mock.patch.multiple(
                    monitor, MODEL=model,
                    ask_claude=lambda cli, m, system, content: told.update({model: system}) or
                    '{"status": "ok", "reason": ""}'):
                self.assertEqual(monitor.judge(b"", None, None, None, "", "m", "cli")[0], "ok")
            self.assertIn('{"status": "ok" | "problem"', told[model])
            self.assertIn(f"Bambu Lab {model} 3D printer", told[model])
        self.assertIn("bed moves down", told["P1S"])
        self.assertNotIn("bed moves down", told["A1"])
        self.assertIn("bed slides", told["A1"])


class ReviewTest(unittest.TestCase):
    """The AI review reads the agent's answer, whatever the agent."""

    def review(self, answer):
        def ask(cli, model, system, content):
            self.asked = content
            if isinstance(answer, Exception):
                raise answer
            return answer

        with unittest.mock.patch.object(monitor, "ask_claude", ask):
            return monitor.judge(b"still", None, None, "a post", "On layer 6.", "m", "cli")

    def test_a_verdict(self):
        self.assertEqual(self.review('Here: {"status": "problem", "reason": "It fell."}'),
                         ("problem", "It fell."))
        self.assertEqual(self.asked[1], (b"still", "image/jpeg"))  # CROP_TOP is 0

    def test_no_verdict(self):
        self.assertEqual(self.review(monitor.AgentError("No answer"))[0], "error")
        self.assertEqual(self.review('{"status": "fine"}')[0], "error")


if __name__ == "__main__":
    unittest.main()
