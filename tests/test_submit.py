"""submit against a fake GitHub: what happens when no runner takes a job."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from irw import cli, client


def job(name, status, conclusion=None, runner=None):
    return {"name": name, "status": status, "conclusion": conclusion, "runner_name": runner}


class Jobs(unittest.TestCase):
    def test_session_of(self):
        self.assertEqual(client.session_of("run (unfolded)"), "unfolded")
        self.assertEqual(client.session_of("run"), "all")

    def test_unserved(self):
        # what GitHub reported for a job it cancelled after 15 min in the queue: no runner name, no steps
        jobs = [job("run (folded)", "completed", "success", "GitHub Actions 12"),
                job("run (unfolded)", "completed", "cancelled", "")]
        self.assertEqual(client.unserved(jobs), ["unfolded"])
        self.assertEqual(client.unserved([job("run (a)", "queued")]), ["a"])
        # cancelled while running is not a missing runner
        self.assertEqual(client.unserved([job("run (a)", "completed", "cancelled", "GitHub Actions 3")]), [])

    def test_give_up_waiting(self):
        queued, running = job("run (a)", "queued"), job("run (b)", "in_progress", runner="GitHub Actions 1")
        self.assertFalse(client.give_up_waiting([queued], 60, 300))
        self.assertTrue(client.give_up_waiting([queued], 301, 300))
        # a running job is let finish: its results are worth having
        self.assertFalse(client.give_up_waiting([queued, running], 301, 300))
        self.assertFalse(client.give_up_waiting([queued], 10_000, None))
        self.assertFalse(client.give_up_waiting([running], 10_000, 300))


class FakeGitHub:
    """Answers the gh calls submit makes. `jobs` is a list of job lists, one per poll; the last one repeats."""

    def __init__(self, jobs, results=(), statuses=None):
        self.jobs, self.results, self.calls, self.polls = list(jobs), results, [], 0
        self.statuses = statuses or {}      # session: status its runner recorded (none: a runner too old to say)
        self.cancelled = False

    def current_jobs(self):
        return self.jobs[min(self.polls, len(self.jobs) - 1)]

    def gh(self, *args, retries=5):
        self.calls.append(args)
        if args[:2] == ("workflow", "run"):
            return ""
        if args[:2] == ("run", "list"):
            branch = [a for a in self.calls[0] if str(a).startswith("ref=")][0][4:]
            return json.dumps([{"databaseId": 7, "displayTitle": branch}])
        if args[:2] == ("run", "view"):
            self.polls += 1
            jobs = self.current_jobs()
            done = self.cancelled or all(j["status"] == "completed" for j in jobs)
            if self.cancelled:
                for j in jobs:
                    if j["status"] != "completed":
                        j.update(status="completed", conclusion="cancelled")
            conclusion = None if not done else ("cancelled" if any(j["conclusion"] == "cancelled" for j in jobs) else "success")
            return json.dumps({"status": "completed" if done else "in_progress", "conclusion": conclusion})
        if args[:2] == ("run", "cancel"):
            self.cancelled = True
            return ""
        if args[0] == "api" and args[-1].endswith("/jobs"):
            return json.dumps({"jobs": self.current_jobs()})
        if args[0] == "api" and args[-1].endswith("/artifacts"):
            return json.dumps({"artifacts": []})
        return ""

    def run(self, *args, cwd=None, check=True, env=None):
        # gh run download: one results-<session> directory per session that ran
        dest = args[args.index("-D") + 1]
        for name in self.results:
            part = os.path.join(dest, f"results-{name}")
            os.makedirs(os.path.join(part, name))
            Path(part, name, "000-home.png").write_bytes(b"png")
            Path(part, "index.json").write_text(json.dumps({
                "sessions": {name: {"steps": 1, "captured": 1, "seconds": 1.0, "done": {},
                                    **({"status": self.statuses[name]} if name in self.statuses else {})}},
                "steps": [{"n": 0, "session": name, "id": "home", "file": f"{name}/000-home.png"}]}))
        return mock.Mock(returncode=0, stderr="")


class Submit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.payload = os.path.join(self.tmp.name, "payload")
        os.makedirs(os.path.join(self.payload, "Demo.app"))
        Path(self.payload, "manifest.json").write_text(json.dumps({"app": "Demo.app", "sessions": [{"name": "folded"}, {"name": "unfolded"}]}))
        self.out = os.path.join(self.tmp.name, "out")
        self.clock = [1000.0]

    def tearDown(self):
        self.tmp.cleanup()

    def submit(self, fake, **kw):
        def sleep(s):
            self.clock[0] += s
        with mock.patch.object(client, "_gh", fake.gh), mock.patch.object(client, "_run", fake.run), \
                mock.patch.object(client, "push_branch"), mock.patch.object(client, "delete_branch"), \
                mock.patch.object(client.time, "sleep", sleep), mock.patch.object(client.time, "time", lambda: self.clock[0]):
            return client.submit(self.payload, "me/irw", "git@example:p.git", self.out, report=lambda *_: None, **kw)

    def test_no_runner_at_all_is_its_own_error(self):
        fake = FakeGitHub([[job("run (folded)", "queued"), job("run (unfolded)", "queued")]])
        with self.assertRaisesRegex(client.NoRunner, "no runner took folded, unfolded"):
            self.submit(fake, queue_timeout=300)
        self.assertTrue(fake.cancelled)
        # cancelled once the queue timeout passed, not at the overall timeout
        self.assertLess(self.clock[0] - 1000, 400)

    def test_one_session_without_a_runner_keeps_the_other(self):
        # GitHub cancelled the unfolded job after its own wait; the folded one ran
        fake = FakeGitHub([[job("run (folded)", "in_progress", runner="r1"), job("run (unfolded)", "queued")],
                           [job("run (folded)", "completed", "success", "r1"), job("run (unfolded)", "completed", "cancelled", "")]],
                          results=["folded"])
        self.assertEqual(self.submit(fake, queue_timeout=None), "no-runner")
        self.assertFalse(fake.cancelled)
        index = json.loads(Path(self.out, "index.json").read_text())
        self.assertEqual(list(index["sessions"]), ["folded"])

    def test_a_running_job_is_not_cancelled_for_a_queued_one(self):
        fake = FakeGitHub([[job("run (folded)", "in_progress", runner="r1"), job("run (unfolded)", "queued")]] * 60
                          + [[job("run (folded)", "completed", "success", "r1"), job("run (unfolded)", "queued")]],
                          results=["folded"])
        self.assertEqual(self.submit(fake, queue_timeout=60), "no-runner")
        # the run was cancelled only after the folded job had finished
        self.assertTrue(fake.cancelled)
        self.assertGreater(self.clock[0] - 1000, 60 * 15)

    def test_one_session_on_its_own(self):
        fake = FakeGitHub([[job("run (unfolded)", "completed", "success", "r1")]], results=["unfolded"])
        self.assertEqual(self.submit(fake, only=["unfolded"]), "success")
        self.assertIn('sessions=["unfolded"]', fake.calls[0])
        self.out = os.path.join(self.tmp.name, "out2")
        with self.assertRaisesRegex(client.ClientError, "no session named sideways"):
            self.submit(FakeGitHub([[]]), only=["sideways"])

    def test_the_status_of_the_results_decides(self):
        done = [job("run (folded)", "completed", "failure", "r1"), job("run (unfolded)", "completed", "success", "r2")]
        fake = FakeGitHub([done], results=["folded", "unfolded"], statuses={"folded": "step-errors", "unfolded": "passed"})
        self.assertEqual(self.submit(fake), "step-errors")
        self.assertEqual(json.loads(Path(self.out, "index.json").read_text())["status"], "step-errors")
        self.assertEqual(len(Path(self.out, "timing.tsv").read_text().splitlines()), 3)     # a header, two steps

    def test_a_session_without_results_makes_them_incomplete(self):
        done = [job("run (folded)", "completed", "success", "r1"), job("run (unfolded)", "completed", "failure", "r2")]
        fake = FakeGitHub([done], results=["folded"], statuses={"folded": "passed"})
        self.assertEqual(self.submit(fake), "incomplete")

    def test_results_of_an_older_runner_fall_back_on_the_conclusion(self):
        done = [job("run (folded)", "completed", "success", "r1"), job("run (unfolded)", "completed", "success", "r2")]
        fake = FakeGitHub([done], results=["folded", "unfolded"], statuses={"folded": "passed"})
        self.assertEqual(self.submit(fake), "success")
        self.assertNotIn("status", json.loads(Path(self.out, "index.json").read_text()))

    def test_cli_exit_codes(self):
        def fake_submit(conclusion=None, error=None):
            def f(*a, **kw):
                if error:
                    raise error
                return conclusion
            return f
        args = ["submit", self.payload, "--repo", "me/irw", "--remote", "r", "--out", self.out]
        with mock.patch.object(client, "submit", fake_submit("success")):
            self.assertEqual(cli.main(args), 0)
        with mock.patch.object(client, "submit", fake_submit("failure")):
            self.assertEqual(cli.main(args), 1)
        for status, code in (("passed", 0), ("step-errors", 4), ("incomplete", 1)):
            with mock.patch.object(client, "submit", fake_submit(status)):
                self.assertEqual(cli.main(args), code, status)
        with mock.patch.object(client, "submit", fake_submit("no-runner")):
            self.assertEqual(cli.main(args), cli.NO_RUNNER)
        with mock.patch.object(client, "submit", fake_submit(error=client.NoRunner("nothing ran"))), \
                mock.patch("sys.stderr"):
            self.assertEqual(cli.main(args), cli.NO_RUNNER)
        seen = {}

        def capture(*a, **kw):
            seen.update(kw)
            return "success"
        with mock.patch.object(client, "submit", capture):
            cli.main(args + ["--queue-timeout", "5"])
            self.assertEqual(seen["queue_timeout"], 300)
            cli.main(args + ["--queue-timeout", "0"])
            self.assertIsNone(seen["queue_timeout"])
            cli.main(args + ["--session", "unfolded"])
            self.assertEqual(seen["only"], ["unfolded"])
            earlier = os.path.join(self.tmp.name, "earlier")
            os.makedirs(earlier)
            Path(earlier, "index.json").write_text(json.dumps({"sessions": {
                "folded": {"status": "passed"}, "unfolded": {"status": "step-errors"}}, "steps": []}))
            with mock.patch("sys.stdout"):
                cli.main(args + ["--rerun", earlier])
            self.assertEqual(seen["only"], ["unfolded"])


if __name__ == "__main__":
    unittest.main()
