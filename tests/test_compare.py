"""irw compare: screenshots of two results paired by session and step id."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from irw import cli, compare

from .test_capture import write_png

try:
    from PIL import Image
except ImportError:
    Image = None


def results(root, steps):
    """A results directory: steps is [(session, id, picture)], picture a callable writing a PNG at a path, or None
    for a step without a screenshot."""
    index = {"status": "passed", "sessions": {}, "steps": []}
    n = {}
    for session, step_id, picture in steps:
        i = n[session] = n.get(session, -1) + 1
        rel = f"{session}/{i:03d}-{step_id}.png" if picture else None
        if picture:
            os.makedirs(os.path.join(root, session), exist_ok=True)
            picture(os.path.join(root, rel))
        index["steps"].append({"n": i, "session": session, "id": step_id, "file": rel,
                               **({} if picture else {"error": "screenshot failed"})})
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "index.json"), "w") as f:
        json.dump(index, f)
    return root


def screen(color=(240, 240, 240), box=None, size=(400, 800)):
    """A picture: a plain screen, with a black box in fractions of it."""
    def draw(path):
        im = Image.new("RGB", size, color)
        if box:
            w, h = size
            im.paste((0, 0, 0), (round(box[0] * w), round(box[1] * h), round(box[2] * w), round(box[3] * h)))
        im.save(path)
    return draw


class Pairing(unittest.TestCase):
    def test_steps_pair_by_session_id_and_occurrence(self):
        index = {"steps": [{"session": "a", "id": "home"}, {"session": "a", "id": "list"}, {"session": "a", "id": "home"},
                           {"session": "b", "id": "home"}, {"session": "a", "id": None}]}
        self.assertEqual(list(compare.keyed(index)), [("a", "home", 0), ("a", "list", 0), ("a", "home", 1), ("b", "home", 0)])
        self.assertEqual(list(compare.keyed(index, ["b"])), [("b", "home", 0)])

    def test_regions(self):
        self.assertEqual(compare.parse_region("0,0,1,0.05"), (0, 0, 1, 0.05))
        for bad in ("0,0,1", "1,0,0,1", "0,0,2,1", "a,b,c,d"):
            with self.assertRaises(ValueError):
                compare.parse_region(bad)


class Compare(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run_dir, self.ref = os.path.join(self.tmp.name, "run"), os.path.join(self.tmp.name, "ref")

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *extra):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            code = cli.main(["compare", self.run_dir, self.ref, *extra])
        return code, out.getvalue()

    def test_byte_identical_and_missing_need_no_pillow(self):
        results(self.ref, [("main", "a", write_png), ("main", "b", write_png), ("main", "c", write_png)])
        results(self.run_dir, [("main", "a", write_png), ("main", "b", None), ("main", "d", write_png)])
        with mock.patch.dict(sys.modules, {"PIL": None}):
            r = compare.compare(self.run_dir, self.ref)
        self.assertEqual([(e["id"], e["status"], e.get("missing_in")) for e in r["steps"]],
                         [("a", "identical", None), ("b", "missing", "run"), ("c", "missing", "run"), ("d", "missing", "reference")])
        self.assertFalse(r["pillow"])
        code, text = self.cli()
        self.assertEqual(code, 1)
        self.assertIn("compared 4 steps: 1 identical, 0 near-identical, 0 different, 3 missing", text)
        self.assertIn("main c  (no screenshot in the run)", text)

    def test_without_pillow_other_pairs_are_not_compared(self):
        results(self.ref, [("main", "a", write_png)])
        results(self.run_dir, [("main", "a", lambda p: write_png(p, 5, 8))])
        with mock.patch.dict(sys.modules, {"PIL": None}):
            code, text = self.cli()
        self.assertEqual(code, 2)
        self.assertIn("1 not-compared", text)
        self.assertIn("Pillow is not installed", text)

    @unittest.skipUnless(Image, "Pillow is not installed")
    def test_near_identical_different_and_ignored_regions(self):
        results(self.ref, [("main", "same", screen()), ("main", "speck", screen()), ("main", "moved", screen()),
                           ("main", "clock", screen()), ("main", "wide", screen()), ("open", "same", screen())])
        results(self.run_dir, [
            ("main", "same", screen()),
            ("main", "speck", screen(box=(0.5, 0.5, 0.52, 0.51))),     # 0.02 % of the screen
            ("main", "moved", screen(box=(0, 0.3, 1, 0.5))),           # a fifth of it
            ("main", "clock", screen(box=(0.4, 0, 0.6, 0.04))),        # in the status bar only
            ("main", "wide", screen(size=(800, 400))),
            ("open", "same", screen(color=(239, 240, 240))),             # re-encoded, invisibly different
        ])
        r = compare.compare(self.run_dir, self.ref, ignore=[(0, 0, 1, 0.05)])
        # pairs compared side by side, in worker processes, give the same report in the same order
        self.assertEqual(compare.compare(self.run_dir, self.ref, ignore=[(0, 0, 1, 0.05)], jobs=3), r)
        got = {(e["session"], e["id"]): e for e in r["steps"]}
        self.assertEqual(got["main", "same"]["status"], "identical")
        self.assertEqual(got["main", "speck"]["status"], "near-identical")
        self.assertEqual(got["main", "moved"]["status"], "different")
        self.assertAlmostEqual(got["main", "moved"]["share"], 0.2, places=2)
        self.assertEqual(got["main", "clock"]["status"], "near-identical")
        self.assertEqual((got["main", "wide"]["status"], got["main", "wide"]["reason"]), ("different", "sizes differ: 800x400 and 400x800"))
        self.assertEqual((got["open", "same"]["status"], got["open", "same"]["share"]), ("near-identical", 0))
        # without the ignored region the clock counts
        r = compare.compare(self.run_dir, self.ref, sessions=["main"])
        self.assertEqual({e["id"]: e["status"] for e in r["steps"]}["clock"], "different")
        self.assertNotIn("open", {e["session"] for e in r["steps"]})

    @unittest.skipUnless(Image, "Pillow is not installed")
    def test_cli_text_json_and_exit_code(self):
        results(self.ref, [("main", "a", screen()), ("main", "b", screen())])
        results(self.run_dir, [("main", "a", screen()), ("main", "b", screen(box=(0.5, 0.5, 0.52, 0.51)))])
        code, text = self.cli("--json", os.path.join(self.tmp.name, "c.json"))
        self.assertEqual(code, 0)
        self.assertIn("1 identical, 1 near-identical", text)
        with open(os.path.join(self.tmp.name, "c.json")) as f:
            self.assertEqual(json.load(f)["counts"]["near-identical"], 1)
        code, text = self.cli("--json", "-", "--threshold", "0")
        self.assertEqual((code, json.loads(text)["counts"]["different"]), (1, 1))
        shutil.rmtree(self.ref)
        code, text = self.cli()
        self.assertEqual(code, 2)
        self.assertIn("not readable results", text)
        code, text = self.cli("--ignore", "0,0,1")
        self.assertEqual(code, 2)
        code, text = self.cli("--jobs", "0")
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
