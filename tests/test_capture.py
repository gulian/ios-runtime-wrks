import json
import os
import struct
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path

from irw.capture import capture_session, needs_rotation, png_size, session_ok
from irw.manifest import validate


def write_png(path, width=4, height=8):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class FakeApp(threading.Thread):
    """Plays the app's part of the protocol in a directory: announce a step, wait for the ack, go on."""

    def __init__(self, directory, steps, signals, skip=(), finish=True):
        super().__init__(daemon=True)
        self.directory, self.steps, self.signals, self.skip, self.finish = directory, steps, signals, set(skip), finish

    def run(self):
        for n, step in enumerate(self.steps):
            if n in self.skip:
                continue          # a step that never signals
            with open(os.path.join(self.directory, self.signals["ready"].format(n=n)), "w") as f:
                json.dump(step, f)
            ack = os.path.join(self.directory, self.signals["ack"].format(n=n))
            deadline = time.time() + 5
            while not os.path.exists(ack) and time.time() < deadline:
                time.sleep(0.01)
        if self.finish:
            with open(os.path.join(self.directory, self.signals["done"]), "w") as f:
                json.dump({"steps": len(self.steps)}, f)


class Loop(unittest.TestCase):
    def run_session(self, steps, manifest=None, screenshot=write_png, **app):
        m = validate({"app": "a.app", "step_timeout": 1, **(manifest or {})})
        with tempfile.TemporaryDirectory() as d:
            signals, out = os.path.join(d, "signals"), os.path.join(d, "out")
            os.makedirs(signals)
            FakeApp(signals, steps, m["signals"], **app).start()
            result = capture_session("main", signals, out, screenshot, m, report=lambda _: None)
            files = sorted(os.listdir(os.path.join(out, "main")))
        return result, files

    def test_every_step_is_captured_in_order(self):
        result, files = self.run_session([{"id": "home"}, {"id": "list"}, {"id": "detail"}])
        self.assertEqual(files, ["000-home.png", "001-list.png", "002-detail.png"])
        self.assertEqual(result["done"], {"steps": 3})
        self.assertTrue(session_ok(result))
        self.assertEqual(result["steps"][1]["file"], "main/001-list.png")

    def test_ids_cannot_escape_the_output_directory(self):
        result, files = self.run_session([{"id": "../../etc/passwd"}, {"id": ""}, {}])
        self.assertEqual(files, ["000-..-..-etc-passwd.png", "001-step.png", "002-step.png"])
        self.assertTrue(all("/" not in f for f in files))

    def test_renamed_signals_and_keys(self):
        result, files = self.run_session(
            [{"etape": "accueil"}],
            manifest={"signals": {"ready": "pret-{n:03d}.json", "done": "fin.json"}, "info_keys": {"id": "etape"}})
        self.assertEqual(files, ["000-accueil.png"])
        self.assertTrue(session_ok(result))

    def test_an_error_reported_by_the_app_fails_the_session(self):
        self.assertFalse(session_ok({"steps": [{"file": "a.png"}], "done": {"error": "boom"}}))
        self.assertFalse(session_ok({"steps": [{"file": "a.png"}], "done": {"erreur": "boom"}}, error_key="erreur"))
        self.assertTrue(session_ok({"steps": [{"file": "a.png"}], "done": {"erreur": "boom"}}))

    def test_a_silent_step_is_recorded_and_the_session_goes_on(self):
        result, files = self.run_session([{"id": "a"}, {"id": "b"}, {"id": "c"}], skip=[1])
        self.assertEqual(files, ["000-a.png", "002-c.png"])
        self.assertEqual(result["steps"][1]["error"], "no signal")
        self.assertFalse(session_ok(result))

    def test_an_app_that_stops_answering_ends_the_session(self):
        result, _ = self.run_session([{"id": "a"}], manifest={"max_missing": 2}, finish=False)
        self.assertIn("without a signal", result["done"]["error"])
        self.assertFalse(session_ok(result))

    def test_a_failed_screenshot_is_reported_but_acknowledged(self):
        result, files = self.run_session([{"id": "a"}], screenshot=lambda path: None)
        self.assertEqual(files, [])
        self.assertEqual(result["steps"][0]["error"], "screenshot failed")
        self.assertEqual(result["done"], {"steps": 1})        # the app was not left waiting
        self.assertFalse(session_ok(result))

    def test_a_truncated_screenshot_is_retried(self):
        calls = []

        def flaky(path):
            calls.append(path)
            if len(calls) == 1:
                Path(path).write_bytes(b"\x89PNG")
            else:
                write_png(path)
        result, files = self.run_session([{"id": "a"}], screenshot=flaky)
        self.assertEqual(len(calls), 2)
        self.assertTrue(session_ok(result))


class Rotation(unittest.TestCase):
    keys = {"id": "id", "width": "width", "height": "height", "orientation": "orientation", "error": "error"}

    def test_only_landscape_interfaces_captured_in_portrait(self):
        self.assertEqual(needs_rotation({"width": 900, "height": 600}, self.keys, (2000, 2800)), 90)
        self.assertEqual(needs_rotation({"width": 900, "height": 600, "orientation": 4}, self.keys, (2000, 2800)), 270)
        self.assertEqual(needs_rotation({"width": 600, "height": 900}, self.keys, (2000, 2800)), 0)
        self.assertEqual(needs_rotation({"width": 900, "height": 600}, self.keys, (2800, 2000)), 0)
        self.assertEqual(needs_rotation({}, self.keys, (2000, 2800)), 0)
        self.assertEqual(needs_rotation({"width": "x"}, self.keys, (2000, 2800)), 0)

    def test_png_size(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.png")
            write_png(p, 3, 5)
            self.assertEqual(png_size(p), (3, 5))
            Path(p).write_bytes(b"not a png")
            self.assertEqual(png_size(p), (0, 0))
            self.assertEqual(png_size(os.path.join(d, "missing.png")), (0, 0))


if __name__ == "__main__":
    unittest.main()
