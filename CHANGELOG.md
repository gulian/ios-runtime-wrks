# Changelog

## 0.10.1

- x86sim: a device that draws no frame after its start is given up after `BOOT_NO_FRAME_SECONDS` (120 s) instead of
  15 minutes, stopped and started again, once. A device that draws but has not reached its home screen yet keeps the
  15 minutes. The restart is printed and recorded in `index.json`; a second start without a frame ends the run with
  an error.

## 0.10.0

- `irw compare --jobs N` compares that many pairs at once, each in a process of its own; by default one per
  processor, at most 8. Comparing two runs of 338 screenshots went from 37 s to 6 s on a 24-thread machine.

## 0.9.1

- docs/adopting.md: what a second app needs, from the pilot inside it to reading the results.
- The tests check the documentation's example manifests and the commands and options it mentions.
- `index.json` lists the sessions in the manifest's order, not in the order they finished.

## 0.9.0

- `run --rerun <results>` and `submit --rerun <results>` run only the sessions that did not pass in earlier results.
  `run --session` can be given several times, like `submit --session`.
- `irw merge <results> <newer>` puts sessions run again in place of the old ones: screenshots, steps, logs, status,
  `timing.tsv`.
- `index.json` lists the sessions a run was asked for under `planned`.
- Running only the steps in error stays with the app, which decides its steps: docs/payload.md says how.

## 0.8.0

- `irw compare <run> <reference>`: pairs screenshots by session and step id and says which are identical,
  near-identical, different or missing, as text or JSON, with a threshold, regions to leave out and an exit code a
  script can use. Needs Pillow, except to recognise byte-identical files.

## 0.7.0

- `timing.tsv` next to `index.json`: one line per step with its session, number, id, time, screenshot time, status
  and error. `submit` writes it for the merged results.
- The end of a run lists its five slowest steps (`--slowest N`; without their ids when the run is `quiet`).
- `max_step_seconds` in the manifest: a step that took longer, as the runner measures it, fails. The first step of a
  session, which also counts the launch, is not judged.
- `irw report <results>`: status, sessions, slowest steps and failed steps of results already there; `--json` for
  every step, `--table` writes `timing.tsv` for older results.

## 0.6.0

- x86sim: the app's log keeps its last million lines instead of 50,000, so a long run no longer loses its first
  steps. `x86sim.log_lines` in the manifest changes the number; a log that goes over says so, and `index.json` gives
  each log's length under `x86sim.logs`.
- On the Mac, `log show` covers the whole run when it lasted more than an hour.
- Each step has `at`, the time its screenshot was taken, to find it in the app's log.

## 0.5.0

- A run says how it went in `index.json`: `status` is `passed`, `step-errors` or `incomplete`, for the run and for
  each session. A run whose screenshots are all there but where a step failed a check (a black screen) is
  `step-errors`; it is no longer reported like a run that lost screenshots or a session.
- `irw run` and `irw submit` exit with 4 for `step-errors`, 1 for `incomplete` (as before), 0 for `passed`. `submit`
  reads the status from the merged results, and goes by the run's conclusion for results of an older runner.

## 0.4.0

- `submit` names the sessions that never got a machine and exits with 3, keeping the results of those that ran.
  `--queue-timeout` cancels a run stuck in the queue, `--session` runs one session on its own.
- Sealed results no longer carry macOS `._` files.

## 0.3.0

- `max_black` in the manifest: a step whose screenshot is almost entirely black fails.
- A step with an error of its own fails its session.

## 0.2.0

- `run --backend x86sim`: the same payload on an x86-64 Linux machine, through x86sim. Same manifest, same
  results. Sessions run side by side, one device each. Devices stay up between runs and stop after 15 idle minutes.
  There is one lock per device, and the app is only reinstalled when it changed. What the manifest asks and this
  backend cannot do is reported, never dropped. See docs/local-linux.md.
- `x86sim.skip_env` in the manifest: variables kept from the app on this backend only.
- `host/x86sim/`: an idempotent install script (with `--check`), uninstall, and the sandbox: a dedicated user, a
  memory-capped slice, a guard, an idle stop.
- `irw x86sim status|stop`.
- The capture loop can end a session as soon as the app is gone, instead of waiting out the timeouts.

## 0.1.0

First release.

- `run`: boot one simulator per session, install the app, capture a screenshot for every step the app announces.
- `submit`: push a payload through a git repository, start the run, bring the results back, clean up.
- Sealed results for apps that are not public.
- Hinge and display selection for foldable devices.
- Layers for large resources that rarely change.
