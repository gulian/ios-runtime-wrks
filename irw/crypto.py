"""Sealing results so that only the caller can read them.

A public CI run has public artifacts. When the screenshots are not meant for everyone, the runner packs them
into a tar, encrypts it with a fresh random key, and encrypts that key with the caller's RSA public key. The
private key never leaves the caller's machine. Only the `openssl` command line is used, because it ships with
both macOS (LibreSSL) and Linux (OpenSSL) and the two have to agree.

    results.tar.enc   AES-256-CBC, key derived with PBKDF2 from the random secret
    results.mac       HMAC-SHA256 of results.tar.enc, keyed with the same secret
    results.key       the secret, RSA-OAEP encrypted to the recipient
"""
import os
import subprocess
import tempfile

FILES = ("results.tar.enc", "results.mac", "results.key")
APPLE_DOUBLE = b"\x00\x05\x16\x07"


class CryptoError(RuntimeError):
    pass


def _openssl(*args, stdin=None):
    r = subprocess.run(["openssl", *args], input=stdin, capture_output=True)
    if r.returncode != 0:
        raise CryptoError("openssl " + args[0] + " failed: " + r.stderr.decode(errors="replace").strip()[:300])
    return r.stdout


def keygen(private_path, public_path):
    _openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", private_path)
    os.chmod(private_path, 0o600)
    _openssl("pkey", "-in", private_path, "-pubout", "-out", public_path)


def _mac(secret_path, data_path):
    with open(secret_path) as f:
        secret = f.read().strip()
    out = _openssl("dgst", "-sha256", "-mac", "HMAC", "-macopt", "hexkey:" + secret, data_path)
    return out.decode().strip().rsplit(" ", 1)[-1].lower()


def seal(source_dir, public_key_path, dest_dir):
    """Encrypt the content of source_dir to the public key. dest_dir receives the three FILES."""
    os.makedirs(dest_dir, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        secret, tar = os.path.join(tmp, "secret"), os.path.join(tmp, "results.tar")
        with open(secret, "wb") as f:
            f.write(_openssl("rand", "-hex", "32").strip() + b"\n")
        # macOS tar stores extended attributes as "._name" entries, and Simulator screenshots carry some
        # (com.apple.metadata:kMDItemIsScreenCapture): without this, every screenshot comes back with a twin
        r = subprocess.run(["tar", "-cf", tar, "-C", source_dir, "."], capture_output=True,
                           env=dict(os.environ, COPYFILE_DISABLE="1"))
        if r.returncode != 0:
            raise CryptoError("tar failed: " + r.stderr.decode(errors="replace").strip()[:300])
        enc = os.path.join(dest_dir, FILES[0])
        _openssl("enc", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-md", "sha256", "-salt",
                 "-pass", "file:" + secret, "-in", tar, "-out", enc)
        with open(os.path.join(dest_dir, FILES[1]), "w") as f:
            f.write(_mac(secret, enc) + "\n")
        _openssl("pkeyutl", "-encrypt", "-pubin", "-inkey", public_key_path, "-pkeyopt", "rsa_padding_mode:oaep",
                 "-in", secret, "-out", os.path.join(dest_dir, FILES[2]))


def unseal(sealed_dir, private_key_path, dest_dir):
    """Check and decrypt what seal() wrote. Raises CryptoError if the data was altered or the key is wrong."""
    for name in FILES:
        if not os.path.exists(os.path.join(sealed_dir, name)):
            raise CryptoError(f"{name} is missing: not a sealed result")
    os.makedirs(dest_dir, exist_ok=True)
    enc = os.path.join(sealed_dir, FILES[0])
    with tempfile.TemporaryDirectory() as tmp:
        secret, tar = os.path.join(tmp, "secret"), os.path.join(tmp, "results.tar")
        _openssl("pkeyutl", "-decrypt", "-inkey", private_key_path, "-pkeyopt", "rsa_padding_mode:oaep",
                 "-in", os.path.join(sealed_dir, FILES[2]), "-out", secret)
        with open(os.path.join(sealed_dir, FILES[1])) as f:
            expected = f.read().strip().lower()
        if _mac(secret, enc) != expected:
            raise CryptoError("the sealed result does not match its MAC: refusing to open it")
        _openssl("enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-md", "sha256",
                 "-pass", "file:" + secret, "-in", enc, "-out", tar)
        r = subprocess.run(["tar", "-xf", tar, "-C", dest_dir], capture_output=True)
        if r.returncode != 0:
            raise CryptoError("tar failed: " + r.stderr.decode(errors="replace").strip()[:300])
    drop_apple_double(dest_dir)


def drop_apple_double(directory):
    """Remove the "._name" files macOS tar adds for extended attributes (results sealed before COPYFILE_DISABLE).
    Only files that start with the AppleDouble magic go: a "._" file the app wrote itself stays."""
    for root, _, files in os.walk(directory):
        for name in files:
            path = os.path.join(root, name)
            if name.startswith("._") and not os.path.islink(path):
                with open(path, "rb") as f:
                    head = f.read(4)
                if head == APPLE_DOUBLE:
                    os.remove(path)
