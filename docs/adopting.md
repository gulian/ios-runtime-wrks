# Adopting it in your app

What it takes to get screenshots of a second app, from the code inside the app to a run on GitHub. The demo app
([demo/Demo.swift](../demo/Demo.swift), [demo/manifest.json](../demo/manifest.json)) is the smallest complete
example; this page is the checklist around it.

## 1. A pilot inside the app

The app walks through its own screens. Nothing taps for it. Add a small piece of code, often called a pilot, that
only starts when an environment variable is set (`IRW_SESSION` in the demo), so it never runs for a user.

For each step `N`, from 0:

1. Put the screen up: navigate, open the sheet, scroll, load the data.
2. Wait until it has settled. Wait for the state you asked for to be the one on screen; do not sleep for a fixed
   time. A pause that is long enough on one machine is too short on a slower one.
3. Write `ready-NNN.json` (three digits) into `Library/IRW/` of the app's data container: to a temporary name,
   then rename. Put `"id"` in it: it becomes the screenshot's name (`NNN-<id>.png`) and is how runs are compared
   and steps chosen, so keep ids stable from one version to the next. Anything else you put in it is kept in
   `index.json` under `info`.
4. Wait for the empty file `ack-NNN`, then go on. If it does not come after a while (the runner's `step_timeout`,
   90 s by default, twice), go on anyway: the runner has recorded the step as missing and is waiting for the next
   one.

When every step is done, write `done.json`. If the pilot cannot even start its scenario, write `done.json` with an
`"error"` key at once, so the runner does not wait for nothing. Seen from the runner, an `error` there means the
session did not finish: its status is `incomplete`.

The whole protocol is in [protocol.md](protocol.md). If the app already has its own file names or keys, the
manifest can rename them (`signals`, `info_keys`) instead of the app.

What makes the screenshots worth having:

- **Each step starts from a known state**: navigation stack, tab, sheets, filters reset, or rebuilt from scratch.
  Then a step shows the same screen whether the whole scenario runs or a session runs again.
- **Check that each action had its effect**: a scroll that moved, a sheet that closed, a list that loaded. A screen
  that stayed in the wrong place is just as stable as the right one.
- **Seed the starting data** from files (`seed` in the manifest) rather than from a network or an account, so
  every run starts from the same point.
- Problems a step finds itself (an unexpected screen, a timeout of its own) can go into its `ready` file: they end
  up in `index.json` under `info`, but the runner does not judge them. What the runner judges: a step without a
  signal or a screenshot, an `error` in `done.json`, and the checks below.

## 2. A build for the Simulator

Any toolchain, as long as it produces a `.app` for the Simulator (arm64 for the Mac). The demo is built with
`swiftc` alone ([demo/build.sh](../demo/build.sh)). On Linux, a cross-compiler works; set `"resign": true` if the
build is not signed the way the Simulator accepts. The local x86sim backend also takes device builds.

## 3. A payload and its manifest

```
payload/
  manifest.json
  MyApp.app/
  fixtures/profile.json
```

```json
{
  "app": "MyApp.app",
  "device": ["iPhone 17", "iPhone 16"],
  "sessions": [{ "name": "main" }, { "name": "dark", "env": { "MYAPP_APPEARANCE": "dark" } }],
  "env": { "IRW_SESSION": "{session}" },
  "seed": [{ "from": "fixtures/profile.json", "to": "Library/Application Support/profile.json" }],
  "max_black": 0.8,
  "max_step_seconds": 40
}
```

- `sessions`: one per variant of the scenario (a pose, a theme, a language). Each gets its own simulator, and its
  own machine on GitHub. The session's name is a directory of the results.
- `env`: what the pilot reads. `{session}` becomes the session's name.
- `seed`: files copied into the app's data container before launch.
- `max_black`: a step whose screenshot is almost entirely black fails. `max_step_seconds`: a step that took longer,
  as the runner measures it, fails. Both are optional, both need no code in the app.

Every field is in [payload.md](payload.md). Check the payload before sending it anywhere:

```sh
python3 -m irw check ./payload
```

## 4. A run

On a Mac, or on Linux with x86sim set up ([local-linux.md](local-linux.md)):

```sh
python3 -m irw run ./payload ./results
python3 -m irw run ./payload ./results --session dark      # one session only
```

On GitHub, from a fork of this repository ([setup.md](setup.md) covers the payload repository and the two secrets):

```sh
python3 -m irw submit ./payload --repo you/ios-runtime-wrks --remote git@github.com:you/payloads.git --out ./results
```

Both exit with 0 when every screenshot is there and no step failed, 4 when every screenshot is there but some step
failed a check, and 1 when something is missing (details in [payload.md](payload.md#status-and-exit-code)).

To keep your app's scripts working while this tool changes, call it from a fixed version: a tag or commit of your
fork, checked out or extracted (`git archive <commit> irw`) once, rather than from a working copy.

## 5. Reading the results

```
results/
  index.json         status, sessions, every step with what the pilot reported
  timing.tsv         one line per step: time, status, error
  main/000-welcome.png
  logs/
```

```sh
python3 -m irw report ./results                   # status, slowest steps, steps that are not ok
python3 -m irw compare ./results ./reference      # what changed since a reference run
python3 -m irw run ./payload ./again --rerun ./results && python3 -m irw merge ./results ./again
```

A session that did not pass can run again on its own and be merged back. Running only some steps is for the pilot
to offer, for instance from a list of ids in its environment ([payload.md](payload.md#running-sessions-again)).

Look at the screenshots themselves before calling a screen done. A step can pass every check and still show the
wrong thing.
