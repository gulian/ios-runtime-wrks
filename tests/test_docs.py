"""The documentation against the code: manifests that validate, and commands and options that exist."""
import contextlib
import io
import json
import os
import re
import unittest

from irw import cli
from irw.manifest import validate

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGES = ["README.md"] + [os.path.join("docs", p) for p in sorted(os.listdir(os.path.join(ROOT, "docs")))]


def read(page):
    with open(os.path.join(ROOT, page)) as f:
        return f.read()


def help_of(command):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
        cli.main([command, "--help"])
    return out.getvalue()


class Docs(unittest.TestCase):
    def test_the_example_manifests_are_valid(self):
        checked = 0
        for page in PAGES:
            for block in re.findall(r"```json\n(\{.*?)```", read(page), re.S):     # whole objects, not fragments
                data = json.loads(block)
                if isinstance(data, dict) and "app" in data:
                    validate(data)
                    checked += 1
        self.assertGreaterEqual(checked, 1)

    def test_commands_and_options_in_the_docs_exist(self):
        commands = set(re.search(r"\{([\w,-]+)\}", help_of("--help")).group(1).split(","))
        for page in PAGES:
            for line in re.findall(r"python3 -m irw ([^\n`]*)", read(page)):
                words = line.split("#")[0].split()
                command = words[0]
                self.assertIn(command, commands | {"--version"}, f"{page}: {line}")
                text = help_of(command)
                for option in [w.split("=")[0] for w in words if w.startswith("--")]:
                    self.assertIn(option, text, f"{page}: {line}")


if __name__ == "__main__":
    unittest.main()
