import os
import subprocess
import tempfile
import unittest
from unittest import mock

from irw import crypto


class Seal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.private, self.public = os.path.join(d, "private.pem"), os.path.join(d, "public.pem")
        crypto.keygen(self.private, self.public)
        self.source = os.path.join(d, "results")
        os.makedirs(os.path.join(self.source, "main"))
        with open(os.path.join(self.source, "index.json"), "w") as f:
            f.write('{"steps": []}')
        with open(os.path.join(self.source, "main", "000-home.png"), "wb") as f:
            f.write(os.urandom(200_000))
        self.sealed = os.path.join(d, "sealed")
        crypto.seal(self.source, self.public, self.sealed)

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip(self):
        self.assertEqual(sorted(os.listdir(self.sealed)), sorted(crypto.FILES))
        out = os.path.join(self.tmp.name, "opened")
        crypto.unseal(self.sealed, self.private, out)
        for rel in ("index.json", os.path.join("main", "000-home.png")):
            with open(os.path.join(self.source, rel), "rb") as a, open(os.path.join(out, rel), "rb") as b:
                self.assertEqual(a.read(), b.read())

    def test_nothing_readable_in_the_sealed_files(self):
        for name in crypto.FILES:
            with open(os.path.join(self.sealed, name), "rb") as f:
                data = f.read()
            self.assertNotIn(b"index.json", data)
            self.assertNotIn(b"000-home", data)

    def test_tampering_is_refused(self):
        enc = os.path.join(self.sealed, "results.tar.enc")
        with open(enc, "r+b") as f:
            f.seek(100)
            byte = f.read(1)
            f.seek(100)
            f.write(bytes([byte[0] ^ 1]))
        with self.assertRaisesRegex(crypto.CryptoError, "MAC"):
            crypto.unseal(self.sealed, self.private, os.path.join(self.tmp.name, "opened"))

    def test_another_key_cannot_open(self):
        other, other_pub = os.path.join(self.tmp.name, "other.pem"), os.path.join(self.tmp.name, "other.pub")
        crypto.keygen(other, other_pub)
        with self.assertRaises(crypto.CryptoError):
            crypto.unseal(self.sealed, other, os.path.join(self.tmp.name, "opened"))

    def test_incomplete_results_are_refused(self):
        os.remove(os.path.join(self.sealed, "results.key"))
        with self.assertRaisesRegex(crypto.CryptoError, "results.key is missing"):
            crypto.unseal(self.sealed, self.private, os.path.join(self.tmp.name, "opened"))


class AppleDouble(unittest.TestCase):
    """macOS tar turns extended attributes into "._name" entries; Simulator screenshots have some."""

    def test_seal_asks_tar_not_to_add_them(self):
        seen = []
        real = subprocess.run

        def spy(args, **kw):
            if args[0] == "tar":
                seen.append(kw.get("env") or {})
            return real(args, **kw)
        with tempfile.TemporaryDirectory() as d:
            src, public = os.path.join(d, "src"), os.path.join(d, "public.pem")
            os.makedirs(src)
            crypto.keygen(os.path.join(d, "private.pem"), public)
            with mock.patch.object(crypto.subprocess, "run", spy):
                crypto.seal(src, public, os.path.join(d, "sealed"))
        self.assertEqual([e.get("COPYFILE_DISABLE") for e in seen], ["1"])

    def test_unseal_drops_them(self):
        with tempfile.TemporaryDirectory() as d:
            private, public = os.path.join(d, "private.pem"), os.path.join(d, "public.pem")
            crypto.keygen(private, public)
            src = os.path.join(d, "src")
            os.makedirs(os.path.join(src, "main"))
            with open(os.path.join(src, "main", "000-home.png"), "wb") as f:
                f.write(b"png")
            # what macOS tar wrote for the screenshot, as GNU tar extracts it: a plain file
            with open(os.path.join(src, "main", "._000-home.png"), "wb") as f:
                f.write(crypto.APPLE_DOUBLE + b"\x00\x02\x00\x00Mac OS X        ")
            # a file the app itself named that way stays
            with open(os.path.join(src, "main", "._notes.txt"), "w") as f:
                f.write("mine")
            crypto.seal(src, public, os.path.join(d, "sealed"))
            out = os.path.join(d, "out")
            crypto.unseal(os.path.join(d, "sealed"), private, out)
            self.assertEqual(sorted(os.listdir(os.path.join(out, "main"))), ["._notes.txt", "000-home.png"])


if __name__ == "__main__":
    unittest.main()
