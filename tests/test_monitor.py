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
                pause=lambda: paused.append(True) or 1.0, judge=judge, log=lambda text: None,
                FinishStill=FinishStill, start_checks=Checks, POLL=0.01,
                CHECKS=dict(enabled=True), PAGE=None):
            monitor.watch(args, None)
        self.assertTrue(sent[0].startswith(
            "Watching Two posts on the P1S: judged only by the checks without AI;"))
        self.assertEqual(sent[1], "Possible failure on Two posts: part no longer standing "
                         "where expected: post. It is on layer 6 of 120, about 5% of the way up.")
        self.assertEqual(paused, [True])  # a part that is down pauses at once
        self.assertEqual(sent[2], "Two posts finished on the P1S.")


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
