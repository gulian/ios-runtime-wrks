import os
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
