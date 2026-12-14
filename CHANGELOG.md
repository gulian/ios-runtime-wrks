# Changelog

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
