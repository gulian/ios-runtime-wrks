import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from irw import client
from irw.runner import join_parts


class Parts(unittest.TestCase):
    def test_split_then_join_gives_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "media"))
            big, small = os.path.join(d, "media", "tiles.tar"), os.path.join(d, "manifest.json")
            content = os.urandom(250_000)
            Path(big).write_bytes(content)
            Path(small).write_text("{}")
            client.split_large_files(d, part_size=100_000)
            self.assertEqual(sorted(os.listdir(os.path.join(d, "media"))),
                             ["tiles.tar.part-000", "tiles.tar.part-001", "tiles.tar.part-002"])
            self.assertTrue(os.path.exists(small))
            join_parts(d)
            self.assertEqual(os.listdir(os.path.join(d, "media")), ["tiles.tar"])
            self.assertEqual(Path(big).read_bytes(), content)


class GitTransport(unittest.TestCase):
    """Push a payload and a layer to a local bare repository, then fetch them the way the runner does."""

    def test_push_fetch_and_layers(self):
        with tempfile.TemporaryDirectory() as d:
            remote = os.path.join(d, "remote.git")
            subprocess.run(["git", "init", "-q", "--bare", remote], check=True)

            layer = os.path.join(d, "layer")
            os.makedirs(layer)
            Path(os.path.join(layer, "media.tar")).write_bytes(b"media")
            Path(os.path.join(layer, "shared.txt")).write_text("from the layer")
            client.push_branch(layer, remote, "media-1")

            payload = os.path.join(d, "payload")
            os.makedirs(os.path.join(payload, "Demo.app"))
            Path(os.path.join(payload, "Demo.app", "Info.plist")).write_text("plist")
            Path(os.path.join(payload, "shared.txt")).write_text("from the payload")
            Path(payload, "manifest.json").write_text(json.dumps({"app": "Demo.app", "layers": ["media-1"]}))
            client.push_branch(payload, remote, "run/test")

            dest = os.path.join(d, "fetched")
            client.fetch(dest, remote, "run/test")
            self.assertEqual(Path(os.path.join(dest, "Demo.app", "Info.plist")).read_text(), "plist")
            self.assertEqual(Path(os.path.join(dest, "media.tar")).read_bytes(), b"media")
            self.assertEqual(Path(os.path.join(dest, "shared.txt")).read_text(), "from the payload")
            self.assertFalse(os.path.exists(os.path.join(dest, ".git")))

            client.delete_branch(remote, "run/test")
            refs = subprocess.run(["git", "for-each-ref", "--format=%(refname)"], cwd=remote, capture_output=True, text=True).stdout.split()
            self.assertEqual(refs, ["refs/heads/media-1"])


class Merge(unittest.TestCase):
    def test_two_machines_read_as_one(self):
        with tempfile.TemporaryDirectory() as d:
            parts = []
            for name in ("folded", "unfolded"):
                part = os.path.join(d, name)
                os.makedirs(os.path.join(part, name))
                os.makedirs(os.path.join(part, "logs"))
                Path(part, name, "000-home.png").write_bytes(b"png")
                Path(part, "logs", "runner.txt").write_text(name)
                Path(part, "logs", f"app-{name}-0.txt").write_text("log")
                Path(part, "index.json").write_text(json.dumps({
                    "run": "1", "timings": {"prepare": 1.0},
                    "sessions": {name: {"steps": 1, "captured": 1, "seconds": 2.0, "done": {}}},
                    "steps": [{"n": 0, "session": name, "id": "home", "file": f"{name}/000-home.png"}]}))
                parts.append((name, part))
            out = os.path.join(d, "out")
            client.merge(parts, out)
            index = json.loads(Path(out, "index.json").read_text())
            self.assertEqual(sorted(index["sessions"]), ["folded", "unfolded"])
            self.assertEqual([s["file"] for s in index["steps"]], ["folded/000-home.png", "unfolded/000-home.png"])
            self.assertEqual(index["timings"], {"folded": {"prepare": 1.0}, "unfolded": {"prepare": 1.0}})
            self.assertEqual(sorted(os.listdir(os.path.join(out, "logs"))),
                             ["app-folded-0.txt", "app-unfolded-0.txt", "runner-folded.txt", "runner-unfolded.txt"])
            self.assertTrue(os.path.exists(os.path.join(out, "unfolded", "000-home.png")))


if __name__ == "__main__":
    unittest.main()
