# Security

If you find a way for a run to leak its payload, its secrets or its sealed results, or for a manifest to
make the runner do something outside the app's container and its own work directory, please report it
privately through GitHub's "Report a vulnerability" button on the repository's Security tab rather than in
a public issue.

## What the sealing does and does not promise

- Results are encrypted on the runner with a random key (AES-256-CBC, PBKDF2), authenticated with
  HMAC-SHA256, and the key is encrypted to your RSA public key with OAEP. The private key stays with you.
- The runner itself sees everything in the clear while it works. You are trusting GitHub's hosted runner,
  as with any CI job.
- The public log of a `quiet` run shows timings and counts. Run times, branch names and the fact that a
  run happened are public.
