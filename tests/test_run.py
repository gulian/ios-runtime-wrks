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

import io
import time

from irw import capture, cli, report, runner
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

    def run_payload(self, scripts, only=None, screenshot=write_png, slowest=None, **manifest):
        raw = {"app": "A.app", "step_timeout": 1, "max_missing": 1, **manifest}
        raw.setdefault("sessions", [{"name": n} for n in scripts])
        Path(self.payload, "manifest.json").write_text(json.dumps(raw))
        backend = type("Run", (FakeRun,), {"SCRIPTS": scripts, "SCREENSHOT": staticmethod(screenshot)})
        self.printed = []
        with mock.patch("builtins.print", lambda *a, **kw: self.printed.append(" ".join(map(str, a)))):
            code = runner.run(self.payload, self.out, only, backend=backend, slowest=slowest)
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


def slow_on(needle, seconds):
    """A screenshot that takes `seconds` for the steps whose path holds `needle`."""
    def shoot(path):
        if needle in path:
            time.sleep(seconds)
        write_png(path)
    return shoot


class Timing(RunCase):
    def test_a_step_over_the_limit_fails_on_the_runner_side(self):
        steps = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
        code, index = self.run_payload({"main": (steps, {})}, screenshot=slow_on("001-", 0.4), max_step_seconds=0.3)
        a, b, c = index["steps"]
        self.assertRegex(b["error"], r"^took 0\.\d s, over the 0\.3 s limit \(max_step_seconds\)$")
        self.assertNotIn("error", c)
        self.assertEqual((code, index["status"]), (4, STEP_ERRORS))

    def test_the_first_step_counts_the_launch_and_is_not_judged(self):
        code, index = self.run_payload({"main": ([{"id": "a"}, {"id": "b"}], {})}, screenshot=slow_on("000-", 0.4),
                                       max_step_seconds=0.3)
        self.assertEqual((code, index["status"]), (0, PASSED))

    def test_the_table_and_the_slowest_steps(self):
        steps = [{"id": "a"}, {"id": "b"}, {"id": "c"}, {"id": "d"}]
        code, index = self.run_payload({"main": (steps, {"skip": [2]})}, screenshot=slow_on("001-", 0.3), slowest=2,
                                       max_missing=2)
        lines = Path(self.out, "timing.tsv").read_text().splitlines()
        self.assertEqual(lines[0].split("\t"), list(report.COLUMNS))
        table = [dict(zip(report.COLUMNS, line.split("\t"))) for line in lines[1:]]
        self.assertEqual([(r["n"], r["id"], r["status"]) for r in table],
                         [("0", "a", "ok"), ("1", "b", "ok"), ("2", "", "missing"), ("3", "d", "ok")])
        self.assertEqual(table[2]["error"], "no signal")
        self.assertGreaterEqual(float(table[1]["seconds"]), 0.3)
        said = self.printed[self.printed.index("slowest steps:") + 1:][:2]
        # the step after a missing one counts the wait for it (two timeouts of a second)
        self.assertRegex(said[0], r"^ +2\.\d s  main 003 d$")
        self.assertRegex(said[1], r"^ +0\.\d s  main 001 b$")
        self.assertEqual(len(said), 2)
        self.assertIn("slowest steps:", Path(self.out, "logs", "runner.txt").read_text())

    def test_slowest_without_names(self):
        index = {"steps": [{"session": "main", "n": 3, "id": "secret", "seconds": 9.0, "file": "x"},
                           {"session": "main", "n": 4, "id": "other", "seconds": 2.0, "file": None, "error": "no signal"}]}
        self.assertEqual(report.slowest_lines(index, 5, ids=False), ["slowest steps:", "      9.0 s  main 003",
                                                                     "      2.0 s  main 004 (missing)"])
        self.assertEqual(report.slowest_lines(index, 0), [])
        self.assertEqual(report.slowest_lines({"steps": []}, 5), [])


class ReportCommand(RunCase):
    def test_report_on_results_already_there(self):
        self.run_payload({"main": ([{"id": "a"}, {"id": "b"}, {"id": "c"}], {"skip": [1]})}, max_missing=2)
        os.remove(os.path.join(self.out, "timing.tsv"))
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(cli.main(["report", self.out, "--table"]), 0)
        text = out.getvalue()
        self.assertIn("status: incomplete", text)
        self.assertIn("main 001 : no signal", text)
        self.assertTrue(os.path.exists(os.path.join(self.out, "timing.tsv")))
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            cli.main(["report", self.out, "--json"])
        data = json.loads(out.getvalue())
        self.assertEqual([r["status"] for r in data["steps"]], ["ok", "missing", "ok"])

    def test_report_on_something_else(self):
        with mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(cli.main(["report", self.tmp.name]), 1)
        self.assertIn("not readable results", err.getvalue())


class RunAgain(RunCase):
    def two_sessions(self, open_ok):
        black = black_where() if open_ok else black_where("open/")
        with black[0], black[1]:
            return self.run_payload({"folded": ([{"id": "a"}, {"id": "b"}], {}), "open": ([{"id": "a"}], {})},
                                    max_black=0.8)

    def test_only_the_sessions_that_did_not_pass(self):
        code, index = self.two_sessions(open_ok=False)
        self.assertEqual((code, index["planned"]), (4, ["folded", "open"]))
        self.assertEqual(report.to_run_again(index, ["folded", "open", "side"]), ["open", "side"])
        # results older than the status: the steps decide
        old = {"sessions": {n: {k: v for k, v in s.items() if k != "status"} for n, s in index["sessions"].items()},
               "steps": index["steps"]}
        self.assertEqual(report.to_run_again(old, ["folded", "open"]), ["open"])
        seen = {}
        with mock.patch.object(runner, "run", lambda payload, out, only, **kw: seen.setdefault("only", only) and 0), \
                mock.patch("sys.stdout", io.StringIO()) as said, mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(cli.main(["run", self.payload, os.path.join(self.tmp.name, "again"), "--rerun", self.out]), 0)
            self.assertEqual(seen["only"], ["open"])
            self.assertIn("running again: open", said.getvalue())
            self.assertEqual(cli.main(["run", self.payload, "x", "--rerun", self.out, "--session", "open"]), 2)
            self.assertIn("without --session", err.getvalue())
        # a name the manifest does not have: the run does not start
        with mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(runner.run(self.payload, "x", ["nope", "open"], backend=FakeRun), runner.CANNOT_START)
        self.assertIn("no session named 'nope'", err.getvalue())

    def test_several_sessions_by_name(self):
        code, index = self.run_payload({"a": ([{"id": "x"}], {}), "b": ([{"id": "x"}], {}), "c": ([{"id": "x"}], {})},
                                       only=["a", "c"])
        self.assertEqual((code, index["planned"], list(index["sessions"])), (0, ["a", "c"], ["a", "c"]))

    def test_merge_puts_a_session_run_again_in_place(self):
        self.two_sessions(open_ok=False)
        first = self.out
        Path(first, "logs", "app-open.txt").write_text("old log")
        self.out = os.path.join(self.tmp.name, "again")
        code, again = self.run_payload({"open": ([{"id": "a"}, {"id": "z"}], {})}, only=["open"],
                                       sessions=[{"name": "folded"}, {"name": "open"}])
        self.assertEqual(again["planned"], ["open"])
        Path(self.out, "logs", "app-open.txt").write_text("new log")
        with mock.patch("sys.stdout", io.StringIO()) as said:
            self.assertEqual(cli.main(["merge", first, self.out]), 0)
        self.assertIn("open replaced; status passed", said.getvalue())
        index = json.loads(Path(first, "index.json").read_text())
        self.assertEqual((index["status"], index["planned"]), ("passed", ["folded", "open"]))
        self.assertEqual([(s["session"], s["id"]) for s in index["steps"]],
                         [("folded", "a"), ("folded", "b"), ("open", "a"), ("open", "z")])
        self.assertEqual(sorted(os.listdir(os.path.join(first, "open"))), ["000-a.png", "001-z.png"])
        self.assertEqual(index["sessions"]["open"]["status"], "passed")
        self.assertEqual(index["reruns"][0]["sessions"], ["open"])
        self.assertEqual(Path(first, "logs", "app-open.txt").read_text(), "new log")
        self.assertIn("---- run again (open)", Path(first, "logs", "runner.txt").read_text())
        self.assertEqual(len(Path(first, "timing.tsv").read_text().splitlines()), 5)

    def test_merging_an_incomplete_session_keeps_the_whole_incomplete(self):
        self.two_sessions(open_ok=True)
        first = self.out
        self.out = os.path.join(self.tmp.name, "again")
        self.run_payload({"open": ([{"id": "a"}], {"finish": False})}, only=["open"],
                         sessions=[{"name": "folded"}, {"name": "open"}])
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.main(["merge", first, self.out]), 1)
        self.assertEqual(json.loads(Path(first, "index.json").read_text())["status"], "incomplete")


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
