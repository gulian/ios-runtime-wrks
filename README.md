# ios-runtime-wrks

[![ci](https://github.com/gulian/ios-runtime-wrks/actions/workflows/ci.yml/badge.svg)](https://github.com/gulian/ios-runtime-wrks/actions/workflows/ci.yml)

Run an iOS app in the Simulator on a GitHub Actions Mac and get a screenshot of every screen back.
No Mac on your desk, no UI test target, no Xcode project required.

It exists because I build iOS apps on Linux. The compiler runs fine there, the Simulator does not, and
I wanted to look at my screens before installing anything on a phone.

## How it works

The app drives itself. You hand it a list of screens to walk through; for each one it puts the screen up,
drops a small file saying "step 12 is ready", and waits. The runner sees the file, takes the screenshot,
drops an acknowledgement, and the app moves on. That is the whole protocol: two files per step, in the app's
own data container, readable from the host because the Simulator's filesystem is just a folder.

```
your machine                         GitHub Actions (macOS)
────────────                         ──────────────────────
app built for the Simulator ──┐
manifest.json                 ├──▶   boot simulator(s), install, launch
saved state, scenario, …     ──┘       app: ready-000.json  ─▶ screenshot ─▶ ack-000
                                        app: ready-001.json  ─▶ screenshot ─▶ ack-001
results/                     ◀──       app: done.json
  main/000-welcome.png                index.json, logs, crash reports
  index.json
```

Because the app decides when a screen is ready, there is no sleeping and hoping, and no coordinates to
tap: a hundred screens take a few minutes.

## Try it

Fork the repository and open the **Actions** tab. The `ci` workflow builds the [demo app](demo/Demo.swift)
with nothing but `swiftc`, runs it, and uploads its three screenshots as the `demo-screenshots` artifact.

On a Mac, the same thing locally:

```sh
demo/build.sh /tmp/payload
python3 -m irw run /tmp/payload /tmp/results
open /tmp/results/main
```

## Use it with your app

[docs/adopting.md](docs/adopting.md) goes through it step by step, with a manifest to start from. In short:

1. **Teach the app the protocol.** About forty lines; `Autopilot` in [demo/Demo.swift](demo/Demo.swift) is
   the whole thing, and [docs/protocol.md](docs/protocol.md) is the reference. Guard it behind an
   environment variable so it never runs for a user.
2. **Build for the Simulator** however you like (Xcode, SwiftPM, a cross-compiler on Linux). You need the
   `.app` directory, for `arm64`.
3. **Describe the run** in a `manifest.json` next to it: device, sessions, files to seed into the app's
   container, environment. [docs/payload.md](docs/payload.md) lists every field.
4. **Submit it** from your fork:

   ```sh
   python3 -m irw check ./payload
   python3 -m irw submit ./payload \
     --repo you/ios-runtime-wrks \
     --remote git@github.com:you/payloads.git \
     --out ./results
   ```

   Each session gets its own machine (two simulators side by side do not fit in a standard runner's memory);
   `--together` keeps them on one.

   `submit` pushes the payload to a throwaway branch of the repository you name, starts the `run` workflow,
   waits, downloads the results, then deletes the branch and the artifact.
   [docs/setup.md](docs/setup.md) covers the two secrets the workflow needs.

## Comparing two runs

```sh
python3 -m irw compare ./results ./reference --ignore 0,0,1,0.05
```

pairs the screenshots of two results by session and step id and sorts them into identical, near-identical,
different and missing, as text or JSON. [docs/payload.md](docs/payload.md#comparing-two-runs) has the details.

## When the app is not public

Artifacts of a public repository can be downloaded by anyone, so a run can **seal** its results. Generate a
key pair once, ship the public half in the payload, and the runner encrypts everything it produces
(screenshots, logs, index) before the upload. Only your private key opens it, and it never leaves your machine.

```sh
python3 -m irw keygen ~/.config/irw/private.pem ./payload/recipient.pem
# manifest.json:  "encrypt_to": "recipient.pem", "quiet": true
python3 -m irw submit ./payload … --key ~/.config/irw/private.pem
```

With `quiet`, the public log shows timings and counts and nothing else. The payload itself comes from a
repository of yours, private if you want, read with a deploy key.

## Foldables

A session can ask for a hinge posture and a display, so one run can capture the same scenario folded and
unfolded, side by side:

```json
"device": "iPhone Duo",
"sessions": [
  { "name": "folded" },
  { "name": "unfolded", "display": "primary-1", "hinge": ["sweep 0 180 800"], "upright": true }
]
```

`simctl` has no hinge command. [irw/hinge.m](irw/hinge.m) talks to the Simulator through a virtual HID
service, the way Xcode's own device controls do. It relies on private APIs and may break with a new Xcode.

## On Linux, without a Mac

The same payload also runs on an x86-64 Linux machine through [x86sim](https://github.com/x86sim/x86sim), a
third-party runtime for Apple's iOS simulator. That is what I use for a quick look at two or three screens before
committing: under a minute when the devices are already up, against several on GitHub.

```sh
sudo host/x86sim/install.sh            # once: a sandbox user, a memory cap, x86sim, the runtime, the devices
python3 -m irw run ./payload ./results # --backend x86sim is the default on Linux
```

Devices stay booted between runs and the app is only reinstalled when it changed. Each device has a lock, so two
runs never share one. x86sim only ever runs as its own unprivileged user, capped in memory, with your home
directory out of its sight. Rendering is close to the Mac's, not identical, so the Mac stays the reference.
[docs/local-linux.md](docs/local-linux.md) has the setup, the security model and what does not map.

## What it does not do

- It does not build your app.
- It does not tap, swipe or type: the app walks through its own screens. If you want black-box UI tests,
  XCUITest is the right tool.
- It does not judge your screens. It gives you files with stable names, and `irw compare` tells you which ones
  moved since a reference run; whether a change is right is yours to say.
- It runs in the Simulator, so no camera, no push notifications, no real performance numbers.

## Requirements

- Runner side: a macOS runner with Xcode. Nothing to install, the system Python is enough. Or, for local runs,
  a Linux machine set up for x86sim ([docs/local-linux.md](docs/local-linux.md)).
- Your side: Python 3.9 or later, `git`, `openssl`, and the [GitHub CLI](https://cli.github.com) for `submit`.
  [Pillow](https://pypi.org/project/pillow/) for `compare` and `max_black`; without it, `compare` only recognises
  byte-identical files.

## License

[Apache 2.0](LICENSE). The hinge helper is derived from [serve-sim](https://github.com/EvanBacon/serve-sim);
see [NOTICE](NOTICE).
