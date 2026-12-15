"""`irw run` end to end, with the simulator replaced by a fake app in a directory: what the results say about a run
and what the command exits with."""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from irw import capture, cli, runner
from irw.capture import INCOMPLETE, PASSED, STEP_ERRORS, session_status

from .test_capture import FakeApp, write_png


class FakeRun(runner.Run):
    """runner.Run with the simulator taken out: each session is played by a FakeApp.

    SCRIPTS: {session name: (steps, FakeApp options)}; a session missing from it raises, as a session would whose
    machine failed."""
    SCRIPTS = {}
    SCREENSHOT = staticmethod(write_png)

    def prepare(self):
        self.timings["prepare"] = 0.0

    def session(self, s):
        steps, options = self.SCRIPTS[s["name"]]
        signals = os.path.join(self.work, "signals-" + s["name"])
        os.makedirs(signals)
        FakeApp(signals, steps, self.m["signals"], **options).start()
        result = capture.capture_session(s["name"], signals, self.out, self.SCREENSHOT, self.m, report=self.log)
        self.check_steps(result)
        self.results[s["name"]] = result

    def collect_logs(self):
        pass

    def shutdown(self):
        pass


def black_where(*needles):
    """max_black measures that find the screenshots whose path holds one of `needles` black (Pillow or not)."""
    return mock.patch.multiple(capture, dark_share=lambda path: 0.99 if any(n in path for n in needles) else 0.1), \
        mock.patch.dict(sys.modules, {"PIL": sys.modules.get("PIL") or types.ModuleType("PIL")})


class RunCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.payload = os.path.join(self.tmp.name, "payload")
        self.out = os.path.join(self.tmp.name, "out")
        os.makedirs(os.path.join(self.payload, "A.app"))

    def tearDown(self):
        self.tmp.cleanup()

    def run_payload(self, scripts, only=None, **manifest):
        raw = {"app": "A.app", "step_timeout": 1, "max_missing": 1, **manifest}
        raw.setdefault("sessions", [{"name": n} for n in scripts])
        Path(self.payload, "manifest.json").write_text(json.dumps(raw))
        backend = type("Run", (FakeRun,), {"SCRIPTS": scripts})
        with mock.patch("builtins.print"):
            code = runner.run(self.payload, self.out, only, backend=backend)
        return code, json.loads(Path(self.out, "index.json").read_text())


class Status(RunCase):
    def test_every_screenshot_and_no_error_passes(self):
        code, index = self.run_payload({"main": ([{"id": "a"}, {"id": "b"}], {})})
        self.assertEqual((code, index["status"], index["sessions"]["main"]["status"]), (0, PASSED, PASSED))

    def test_a_step_error_with_every_screenshot_is_not_an_incomplete_run(self):
        # a black screenshot: the step fails, the run is complete all the same
        a, b = black_where("001-")
        with a, b:
            code, index = self.run_payload({"main": ([{"id": "a"}, {"id": "b"}], {})}, max_black=0.8)
        self.assertEqual(index["steps"][1]["error"], "screenshot almost entirely black (99 % of pixels)")
        self.assertEqual((code, index["status"]), (4, STEP_ERRORS))
        self.assertEqual(index["sessions"]["main"]["captured"], 2)

    def test_a_missing_screenshot_makes_the_run_incomplete(self):
        code, index = self.run_payload({"main": ([{"id": "a"}, {"id": "b"}, {"id": "c"}], {"skip": [1]})}, max_missing=2)
        self.assertEqual((code, index["status"]), (1, INCOMPLETE))

    def test_a_session_that_did_not_run_makes_the_run_incomplete(self):
        code, index = self.run_payload({"folded": ([{"id": "a"}], {})}, sessions=[{"name": "folded"}, {"name": "open"}])
        self.assertEqual(index["sessions"]["folded"]["status"], PASSED)
        self.assertNotIn("open", index["sessions"])
        self.assertEqual((code, index["status"]), (1, INCOMPLETE))

    def test_the_worst_session_decides(self):
        a, b = black_where("open/")
        with a, b:
            code, index = self.run_payload({"folded": ([{"id": "a"}], {}), "open": ([{"id": "a"}], {})}, max_black=0.8)
        self.assertEqual({n: v["status"] for n, v in index["sessions"].items()}, {"folded": PASSED, "open": STEP_ERRORS})
        self.assertEqual(code, 4)

    def test_a_payload_that_cannot_start(self):
        Path(self.payload, "manifest.json").write_text("{}")
        with mock.patch("sys.stderr"):
            self.assertEqual(runner.run(self.payload, self.out, backend=FakeRun), runner.CANNOT_START)


class MacLogs(unittest.TestCase):
    def test_log_show_covers_the_whole_run(self):
        r = object.__new__(runner.Run)
        r.m, r.udids, r.executable = {"logs": ["process == \"A\""]}, {"main": "UDID"}, ""
        with tempfile.TemporaryDirectory() as d:
            r.out = d
            os.makedirs(os.path.join(d, "logs"))
            seen = []
            with mock.patch.object(runner, "sh", lambda *a, **kw: seen.append(a) or mock.Mock(stdout="log", stderr="")):
                for minutes, last in ((10, "60m"), (100, "105m")):
                    r.started = runner.time.time() - minutes * 60
                    r.collect_logs()
                    self.assertEqual(seen[-1][seen[-1].index("--last") + 1], last)
            self.assertEqual(Path(d, "logs", "app-main-0.txt").read_text(), "log")


class SessionStatus(unittest.TestCase):
    def test_statuses(self):
        shot = {"file": "main/000-a.png"}
        self.assertEqual(session_status({"steps": [shot], "done": {}}), PASSED)
        self.assertEqual(session_status({"steps": [shot, {**shot, "error": "too slow"}], "done": {}}), STEP_ERRORS)
        # the app said it could not finish, or never said it had: incomplete, whatever the steps
        self.assertEqual(session_status({"steps": [shot], "done": {"error": "boom"}}), INCOMPLETE)
        self.assertEqual(session_status({"steps": [shot], "done": {"failure": "boom"}}, "failure"), INCOMPLETE)
        self.assertEqual(session_status({"steps": [shot], "done": None}), INCOMPLETE)
        self.assertEqual(session_status({"steps": [], "done": {}}), INCOMPLETE)
        self.assertEqual(session_status({"steps": [shot, {"file": None, "error": "no signal"}], "done": {}}), INCOMPLETE)

    def test_worst(self):
        self.assertEqual(capture.worst([PASSED, PASSED]), PASSED)
        self.assertEqual(capture.worst([PASSED, STEP_ERRORS]), STEP_ERRORS)
        self.assertEqual(capture.worst([STEP_ERRORS, INCOMPLETE, PASSED]), INCOMPLETE)
        self.assertEqual(capture.worst([]), INCOMPLETE)

    def test_exit_codes_are_distinct_and_documented(self):
        codes = list(capture.EXIT_CODES.values()) + [runner.CANNOT_START, cli.NO_RUNNER]
        self.assertEqual(len(codes), len(set(codes)))
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        text = Path(root, "docs", "payload.md").read_text()
        for status, code in capture.EXIT_CODES.items():
            self.assertRegex(text, rf"\| {code} \| `{status}`", status)


if __name__ == "__main__":
    unittest.main()
