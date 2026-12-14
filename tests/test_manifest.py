import json
import os
import tempfile
import unittest

from irw.manifest import ManifestError, load, validate


class Validate(unittest.TestCase):
    def test_defaults(self):
        m = validate({"app": "Demo.app"})
        self.assertEqual([s["name"] for s in m["sessions"]], ["main"])
        self.assertEqual(m["signals"]["ready"].format(n=7), "ready-007.json")
        self.assertFalse(m["quiet"])
        self.assertIsNone(m["encrypt_to"])
        self.assertIsNone(m["max_black"])
        self.assertEqual(validate({"app": "Demo.app", "max_black": 0.8})["max_black"], 0.8)

    def test_foldable_sessions(self):
        m = validate({"app": "a.tar.gz", "device": "iPhone Duo", "sessions": [
            {"name": "folded"},
            {"name": "unfolded", "display": "primary-1", "hinge": ["sweep 0 180 800"], "upright": True, "env": {"LANDSCAPE": "1"}},
        ]})
        self.assertEqual(m["device"], ["iPhone Duo"])
        self.assertEqual(m["sessions"][1]["hinge"], ["sweep 0 180 800"])

    def test_renamed_signals(self):
        m = validate({"app": "a.app", "signals": {"dir": "Library/Bench", "ready": "pret-{n:03d}.json", "done": "fin.json"}})
        self.assertEqual(m["signals"]["ready"].format(n=0), "pret-000.json")
        self.assertEqual(m["signals"]["ack"].format(n=0), "ack-000")

    def test_rejections(self):
        bad = [
            {},
            {"app": "/abs/App.app"},
            {"app": "../App.app"},
            {"app": "a.app", "sessions": []},
            {"app": "a.app", "sessions": [{"name": "a"}, {"name": "a"}]},
            {"app": "a.app", "sessions": [{"name": "bad name"}]},
            {"app": "a.app", "sessions": [{"name": "a", "hinge": ["explode"]}]},
            {"app": "a.app", "sessions": [{"name": "a", "display": "primary; rm -rf"}]},
            {"app": "a.app", "env": {"1BAD": "x"}},
            {"app": "a.app", "env": {"OK": 1}},
            {"app": "a.app", "seed": [{"from": "x", "to": "../../etc/passwd"}]},
            {"app": "a.app", "overlays": [{"archive": "m.tar", "into": "/tmp"}]},
            {"app": "a.app", "signals": {"ready": "ready.json"}},
            {"app": "a.app", "signals": {"ready": "a/{n}.json"}},
            {"app": "a.app", "signals": {"extra": "x"}},
            {"app": "a.app", "step_timeout": 0},
            {"app": "a.app", "runtime": "newest"},
            {"app": "a.app", "layers": ["--upload-pack=x"]},
            {"app": "a.app", "quiet": True},
            {"app": "a.app", "encrypt_to": "/etc/key.pem"},
            {"app": "a.app", "max_black": 80},
            {"app": "a.app", "max_black": True},
            {"app": "a.app", "max_black": "0.8"},
        ]
        for raw in bad:
            with self.assertRaises(ManifestError, msg=json.dumps(raw)):
                validate(raw)


class Load(unittest.TestCase):
    def test_missing_files_are_named(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ManifestError, "no manifest.json"):
                load(d)
            with open(os.path.join(d, "manifest.json"), "w") as f:
                json.dump({"app": "Demo.app", "seed": [{"from": "save.json", "to": "Documents/save.json"}]}, f)
            with self.assertRaisesRegex(ManifestError, "app: Demo.app"):
                load(d)
            os.mkdir(os.path.join(d, "Demo.app"))
            with self.assertRaisesRegex(ManifestError, "seed: save.json"):
                load(d)
            open(os.path.join(d, "save.json"), "w").close()
            self.assertEqual(load(d)["app"], "Demo.app")

    def test_a_file_may_come_from_a_layer_until_layers_are_fetched(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "Demo.app"))
            with open(os.path.join(d, "manifest.json"), "w") as f:
                json.dump({"app": "Demo.app", "layers": ["media-1"], "overlays": [{"archive": "media.tar", "into": "A.bundle"}]}, f)
            self.assertEqual(load(d, layers_fetched=False)["layers"], ["media-1"])
            with self.assertRaisesRegex(ManifestError, "overlays: media.tar"):
                load(d)


if __name__ == "__main__":
    unittest.main()
