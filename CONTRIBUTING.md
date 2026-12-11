# Contributing

Bug reports and pull requests are welcome. The project is small on purpose: a runner, a client, a protocol
of two files. Changes that keep it that way are the easiest to merge.

## Working on it

There is nothing to install. Python's standard library and the tools a Mac or a Linux box already have.

```sh
python3 -W error -m unittest discover -s tests -t .
```

The tests run without a Mac: the capture loop takes its screenshot function as an argument, so a fake app
in a temporary directory is enough. What does need a Mac is covered by the `demo` job in CI, which builds
the demo app, runs it in a simulator and checks the three screenshots. If you touch `irw/runner.py`, that
job is your test.

## Ground rules

- No dependencies. The runner starts on a bare macOS image; every `pip install` is a minute of someone's time.
- `openssl` is used through its command line only, and it has to work with both LibreSSL and OpenSSL.
- Anything read from a manifest or from the app is untrusted: validate it in `irw/manifest.py` before it
  reaches a command line or a path.
- When results are sealed, nothing readable may be written to the uploaded directory or to the log.

## Reporting a bug

The run's `logs/runner.txt` and its `index.json` usually say it all. Please include the runner label and
the Xcode version (first lines of the log).
