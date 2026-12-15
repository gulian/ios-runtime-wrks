# The payload

A payload is a directory: the app, a `manifest.json`, and whatever files the app needs to start in a known
state. `python3 -m irw check <dir>` validates it.

```
payload/
  manifest.json
  MyApp.app/            or MyApp.tar.gz, MyApp.zip
  save.json             anything the manifest refers to
  recipient.pem
```

## `manifest.json`

Only `app` is required.

| Field | Default | Meaning |
| --- | --- | --- |
| `app` | | Path to the `.app` directory, or to a `.tar.gz` / `.zip` holding exactly one. |
| `device` | `["iPhone 17", "iPhone 16", "iPhone 15"]` | Simulator device type name, or a list tried in order. |
| `runtime` | `"latest"` | iOS version, such as `"18.2"`. |
| `xcode` | `"default"` | `"latest"` selects the highest `/Applications/Xcode_*.app` on the runner. |
| `sessions` | one, named `main` | See below. Each runs in its own simulator, and `submit` gives each its own machine. |
| `env` | `{}` | Environment variables for the app. `{session}` in a value becomes the session's name. |
| `seed` | `[]` | `{ "from": "save.json", "to": "Library/Application Support/save.json" }`: copy a payload file into the app's data container before launch. |
| `overlays` | `[]` | `{ "archive": "media.tar", "into": "Assets.bundle", "member": "media", "strip": 1 }`: unpack a tar into the app bundle before it is installed. For large resources you would rather not rebuild into the app every time. With `resign`, overlays go in after the signature and are not part of it. |
| `layers` | `[]` | Branches of the payload repository whose files are added to the payload. See below. |
| `resign` | `false` | Re-sign the app ad hoc, without entitlements. Needed for apps not built by Xcode for the Simulator, or carrying entitlements the Simulator's host refuses. |
| `status_bar` | `true` | Freeze the status bar at 9:41 with full battery, so runs compare cleanly. |
| `logs` | `[]` | `log show` predicates; each one is saved for each session. |
| `signals`, `info_keys` | | Rename the protocol's files and keys. See [protocol.md](protocol.md). |
| `step_timeout` | `90` | Seconds to wait for a step, twice, before calling it missing. |
| `max_missing` | `3` | Missing steps in a row before a session is abandoned. |
| `max_steps` | `500` | Hard stop. |
| `max_black` | | A share between 0 and 1, such as `0.8`: a step whose screenshot has more near-black pixels than that fails, even if the app said the screen was ready and stable (a black frame does not move). Checked where the results are collected, with Pillow; without it, `index.json` says so under `not_checked`. |
| `max_step_seconds` | | Seconds, such as `40`: a step that took longer fails. The time is the runner's own, from the previous step's acknowledgement to this step's screenshot, so a screen the app thinks is quick but that reaches the screenshot late fails too. The first step of a session also counts the app's launch and is not judged. |
| `encrypt_to` | | Path to an RSA public key (PEM). Results are sealed to it. |
| `quiet` | `false` | With `encrypt_to`: print only timings and counts to the public log. |
| `x86sim` | `{}` | Only read by the local Linux backend: `{ "skip_env": ["NAME"] }` keeps those variables from the app there, and says so; `"log_lines"` (default 1000000) is how many of the app's last log lines are kept. See [local-linux.md](local-linux.md). |

### Sessions

| Field | Meaning |
| --- | --- |
| `name` | Also the directory the screenshots go to. |
| `env` | Added to the top-level `env` for this session. |
| `display` | A `simctl io` display name, such as `primary-1` for the inner screen of a foldable. |
| `hinge` | Commands for the hinge helper, sent before launch: `angle 130`, `sweep 0 180 800`, `orientation 3`. |
| `upright` | Rotate screenshots that come out portrait while the app reports a landscape window. |

### Layers

A payload goes through git, and some resources are big and rarely change. Push them once as a layer:

```sh
python3 -m irw layer ./media --remote git@github.com:you/payloads.git --name media-2026-01
```

then name the branch in `"layers": ["media-2026-01"]`. The runner adds the layer's files to the payload;
a file the payload already has wins. Files over 90 MB are split on the way in and joined on the runner, so
GitHub's 100 MB limit is not a concern.

## Results

```
results/
  index.json            every step of every session, with what the app reported
  <session>/NNN-<id>.png
  timing.tsv            one line per step: session, n, id, seconds, capture_seconds, status, error
  logs/runner.txt       what the runner did
  logs/app-<session>-<i>.txt
  logs/*.ips            crash reports of the app, if any
```

`index.json`:

```json
{
  "status": "passed",
  "timings": { "prepare": 41.2, "install": 6.0, "sessions": 71.9 },
  "sessions": { "main": { "seconds": 70.3, "done": { "steps": 3 }, "steps": 3, "captured": 3, "status": "passed" } },
  "steps": [
    { "n": 0, "session": "main", "id": "welcome", "file": "main/000-welcome.png",
      "seconds": 1.4, "capture_seconds": 0.6, "at": 1765800000.52, "info": { "id": "welcome", "title": "Welcome" } }
  ]
}
```

`seconds` is the time from the previous step's acknowledgement (or from the start of the session) to this step's
screenshot, `capture_seconds` the screenshot itself, and `at` the Unix time the screenshot was taken: use it to find a
step in the app's log. On the Mac, `log show` covers the whole run (an hour at least). The logs are not split by step:
the protocol does not mark them, and x86sim stamps the app's lines with the device's uptime rather than the time of
day.

With `max_black`, each step also has `black`, its share of near-black pixels, and an `error` when it is over the limit.
With `max_step_seconds`, a step over the limit gets an `error` too.

### Step times

`timing.tsv` has one tab-separated line per step, after a header: `session`, `n`, `id`, `seconds`,
`capture_seconds`, `status` (`ok`, `error`: a check failed, `missing`: no screenshot) and `error`. At the end of a run
the five slowest steps are printed (`--slowest N` on `run` and `submit` changes the number, 0 turns it off; a `quiet`
run prints them without their ids). A step that follows a missing one counts the time spent waiting for it.

```sh
python3 -m irw report ./results              # status, sessions, the ten slowest steps, the steps that are not ok
python3 -m irw report ./results --json       # every step, for a script
```

### Status and exit code

Each session gets a `status`, and the run the worst of them. `irw run` and `irw submit` exit with the run's code:

| Code | Status | Meaning |
| --- | --- | --- |
| 0 | `passed` | Every session finished without an error, every step has its screenshot, no step failed a check. |
| 4 | `step-errors` | Every session finished and every step has its screenshot, but some step has an `error`: a check failed (`max_black`, `max_step_seconds`). The screenshots are all there to look at. |
| 1 | `incomplete` | Something is missing: a session that never ran, a step without its screenshot (`no signal`, `screenshot failed`), or a session that did not finish (the app wrote an `error` in its done file, stopped signalling, died, or ran into `max_steps`). |

`run` exits with 2 when it cannot even start (a manifest error, no backend), `submit` with 3 when some session
never got a machine ([setup.md](setup.md)). A run that is not `passed` exits with a non-zero code either way:
anything that only checks for success keeps working.

## Running sessions again

A session that did not pass can run again on its own, and its results take the place of the old ones:

```sh
python3 -m irw run ./payload ./again --rerun ./results     # the sessions that did not pass in ./results
python3 -m irw run ./payload ./again --session open         # or name them (repeatable); submit takes both too
python3 -m irw merge ./results ./again                      # ./again's sessions replace those of ./results
```

`merge` replaces the screenshots, steps and entries of those sessions, copies the logs over (the runner's log is
appended), records them under `reruns` in `index.json`, rewrites `timing.tsv`, and exits with the status of the
whole, as `run` does. `planned` in `index.json` lists the sessions a run was asked for, so a session that never
ran still counts as missing after a merge.

Running only the steps in error is not something the runner can do: the app decides which steps it plays and in
what order, and numbers them itself, so the runner cannot skip to a step. An app that wants it can read a list of
step ids from its environment (`env` in the manifest) and play only those; `irw report --json` gives the steps that
are not `ok`. The screenshots of such a run are numbered from 0 again, so putting them back among the others is up to
the app's own tooling, by step id.

## Comparing two runs

```sh
python3 -m irw compare ./results ./reference
python3 -m irw compare ./results ./reference --ignore 0,0,1,0.05 --session folded --json diff.json
```

Steps are paired by session and id (the second step of a session with the same id is paired with the second one,
and so on), so two runs line up even when a step was added or removed. Each pair is:

| Status | Meaning |
| --- | --- |
| `identical` | Same pixels. |
| `near-identical` | At most `--threshold` of the pixels (default 0.002, 0.2 %) differ by more than `--pixel` grey levels (default 24 of 255), once both screenshots are reduced to `--width` pixels across (default 300). |
| `different` | More than that, or screenshots of different proportions. |
| `missing` | A step with no screenshot in one of the two (`missing_in` says which). A step that never signalled has no id and is not listed. |
| `not-compared` | Files that differ, without Pillow to look at them. |

`--ignore x0,y0,x1,y1` leaves out a region, in fractions of the screen (repeatable): a clock, an animated corner, the
status bar when the reference comes from another backend. Text goes to the console, the most changed first;
`--json FILE` writes every pair with its share of differing pixels, `--json -` prints only that. `--jobs N` compares
that many pairs at once, each in a process of its own (default: one per processor, at most 8). `compare` exits
with 0 when every pair is identical or near-identical, 1 when some are different or missing, 2 when some could not be
compared or the input is wrong.
