# Running locally on Linux, with x86sim

The GitHub Mac is the reference. Every run there costs a few minutes of queue, boot and upload, and when all I
want is to see whether one screen moved after a one-line change, that is too long. [x86sim](https://github.com/x86sim/x86sim)
runs Apple's iOS simulator runtime on an x86-64 Linux machine, so the same payload can run on the machine I build on:

```sh
python3 -m irw run ./payload ./results                     # on Linux, --backend x86sim is the default
python3 -m irw run ./payload ./results --session unfolded  # one session only
```

Same payload, same manifest, same results (`index.json`, one folder per session, `logs/`). The app does not know
the difference: it speaks the same [protocol](protocol.md).

Use it for quick, targeted checks. x86sim renders through the CPU (lavapipe) and translates arm64 code on the fly,
so timing differs from Apple's Simulator, and rendering differs slightly: no rounded screen corners in screenshots,
a few pixels here and there, an animation that settles a little later. A step that only works when the machine is
fast may fail here and pass on the Mac, and the other way round. When a difference matters, the Mac decides.

## What it costs

On a 12-core desktop (Ryzen 9 3900X, 30 GB), with a foldable in both poses, four steps each:

| | Cold (devices off) | Warm (devices up, app unchanged) |
| --- | --- | --- |
| Boot to home screen | ~37 s | none |
| Unfold the inner screen | ~11 s | none |
| Install the app (~400 MB) | ~55 s, both devices at once | skipped |
| Launch to first step | ~25 s | ~25 s |
| Four steps | ~25 s | ~25 s |
| Whole call | ~2 min 50 s | under 1 min |

Each device takes 2 to 4 GB of memory, plus a few GB for the helpers they share. One device per session, and the
sessions run in parallel.

## How a call goes

1. The manifest is read as on the Mac. Whatever this backend cannot do is printed as `not honoured: …` at the
   start and listed in `index.json` under `x86sim.not_honoured`. Nothing is dropped silently.
2. Each session gets a local device of the requested model, preferably one already in the session's pose.
3. **One lock per device.** A second call waits and says who holds the device and since when. The lock goes away
   with its process, even if it is killed.
4. A device that is already up is reused. Otherwise it boots and the status bar is frozen at 9:41, as on the Mac.
   The wait for the home screen tells a device that is late from one that is stuck: a device that draws, however
   slowly, has 15 minutes; one that has drawn no frame after `BOOT_NO_FRAME_SECONDS` (120) is stopped and started
   again, once. The run says so (`restarted once (no frame)` in the device's line and in `index.json`), and stops
   with an error if the second start draws nothing either. I once waited the full 15 minutes on a device that never
   drew a frame; the next cold boot took 28 s.
5. Foldables: the session's `hinge` commands are played at the home screen, before the app is launched. Unfolding
   over a running app leaves the inner screen black, so a device that has to change pose is restarted first. The
   screenshot must change size and must not be black before the app goes on it.
6. The app is unpacked, its overlays applied, and the result hashed. If that exact build is already on the device,
   it is not installed again. An install by any other tool in the meantime is noticed: x86sim puts the bundle
   somewhere new.
7. Seed files, launch with the environment, then the usual loop: signal, screenshot, acknowledgement. If the app
   dies, the session ends at once with the reason (`the app is not running (last exit: SIGABRT …)`) instead of
   waiting out the step timeouts.
8. Results come back, the devices **stay up**, and a timer stops them after `IDLE_MINUTES` (15) without a call.
   Every call re-arms it. It stops all devices or none: they share helpers.

A log longer than `x86sim.log_lines` loses its earliest lines, and the run says so. `index.json` gives each
session's log and its length under `x86sim.logs`.

Cold and warm timings are printed per device (`duo (folded): boot cold 36.9 s, install 56.3 s, …`) and kept in
`index.json` under `x86sim.devices`.

## What maps, what does not

| Manifest | Here |
| --- | --- |
| `app`, `seed`, `overlays`, `env`, `signals`, `info_keys`, timeouts, `encrypt_to`, `quiet` | as on the Mac |
| `device` | the first name that has a local device of that model |
| `runtime` | must match the devices' runtime, or the run stops and says why |
| `status_bar` | `x86sim status_bar override`, same values |
| `hinge` | `angle A` → `hinge A`, `sweep A B MS` → `hinge B MS` from A, `orientation N` → `orientation N` (same numbers) |
| `display` | not selectable: x86sim captures the screen in use, the inner one when a foldable is open. Reported |
| `upright` | x86sim screenshots come upright already. A portrait capture of a landscape window is still turned, with Pillow if it is installed (else reported) |
| `logs` | predicates are not applied. `logs/app-<session>.txt` has the app's os_log, its last million lines (`x86sim.log_lines` in the manifest); when the app died, `done` in `index.json` gives its last exit. Reported |
| `resign` | not done (no `codesign`). x86sim installs device builds too, converting them. Reported |
| `xcode` | meaningless here. Reported |
| `layers` | not fetched: their files must already be in the payload |
| `max_black` | as on the Mac; Pillow is needed on the machine that calls `irw run`, not in the sandbox |
| `max_step_seconds` | as on the Mac. x86sim is slower than Apple's Simulator: a limit set for the Mac may need room here |

Some things an app does in the Simulator are refused by x86sim. An app that asks for a landscape window with
`requestGeometryUpdate` gets an error back (x86sim's windowing mode refuses programmatic orientation changes);
one app crashed right after that error in two launches out of four. If the manifest passes a variable that makes the app do such a thing, the
manifest can keep it from this backend, and the run says so:

```json
"x86sim": { "skip_env": ["MYAPP_FORCE_LANDSCAPE"] }
```

The Mac ignores this block.

## Security model

x86sim is third-party code: an AppImage that bundles Darling (a macOS userland), a JIT translator and a GPU layer.
It gets the access a sandbox needs and nothing more:

- **It only ever runs as a dedicated system user** (`irwsim` by default): no shell, no sudo, home in mode 0750.
  Never as you, never as root. Every x86sim command, from the backend, the install script or the `sx` helpers,
  goes through `systemd-run --uid=<that user>`. The only thing that runs as root is `systemd-run` itself, plus two
  small scripts of this repository (the guard and the idle stop) that only stop units.
- **It does not see people's homes.** Every unit hides the home directory of each regular user
  (`InaccessiblePaths=`). The payload is not read by x86sim from your directory: the backend copies it in, as a tar
  stream into the dedicated user's own directory. Results come back the same way, and are unpacked by you as plain
  files only (no links, nothing outside the results folder).
- **Memory is capped.** Everything runs in one systemd slice (`SLICE_MEMORY_MAX`, 22 GB by default), each unit
  capped again (`UNIT_MEMORY_MAX`), no swap. A guard stops the whole slice when the machine falls under
  `GUARD_MIN_AVAILABLE_MB` (5 GB) or a unit in it fails. A run does not boot a device under
  `START_MIN_AVAILABLE_MB` (8 GB): it waits.
- **No system-wide relaxation.** x86sim's rootless mode needs user namespaces, which Ubuntu restricts
  (`kernel.apparmor_restrict_unprivileged_userns=1`). That setting is left alone. Instead, a private copy of
  `unshare`, executable only by the dedicated user's group, carries an AppArmor profile that allows exactly that.
  No setuid Darling, no kernel module, no `/opt` install.
- **None of its network features are turned on**: no hub (`x86sim serve`), no tunnel (Tailscale, cloudflared), no
  MCP server, no Apple account sign-in, no OAuth. The only downloads are the pinned AppImage, checked against its
  SHA-256 before it runs, and the iOS runtime, from Apple's public catalog. The AppImage's self-update lives in the
  hub, which never runs.
- **What you need instead**: `sudo` without a password for `systemd-run` and `systemctl`, which in practice means
  an admin account. That is the price of starting units as another user. A narrower setup would need a dedicated
  root helper, which this does not have.

## Setting up a machine

Requirements: x86-64 Linux with glibc 2.39 or later (Ubuntu 24.04+, Debian 13, Fedora 40+), systemd, 16 GB of
memory at the very least (30 GB for two devices side by side), ~45 GB of disk for the runtime and two devices, and
Python 3.9+. For a foldable, or for any input at all, an `Xcode.xip` from developer.apple.com: x86sim takes
SimulatorHID and CoreSimulatorBridge from it. No Mac and no SDK are needed.

```sh
sudo install -D -m 0644 host/x86sim/x86sim.conf.example /etc/irw/x86sim.conf
sudoedit /etc/irw/x86sim.conf        # model, devices, memory, XCODE_XIP
sudo host/x86sim/install.sh          # an hour or so the first time: the runtime is several GB
sudo host/x86sim/install.sh --check  # what is in place, what would change
python3 -m irw x86sim status
```

`install.sh` is idempotent: run it again after changing the configuration. `--check` changes nothing. It compares
every file the install would place with the one on the machine, shows the differences, and lists what is missing
(user, AppArmor profile, slice, x86sim, runtime, devices). What it places:

| Where | What |
| --- | --- |
| `/etc/irw/x86sim.conf` | the configuration (from the example, if there is none) |
| user and group (`SIM_USER`, `SIM_UID`), home 0750 | the only account that runs x86sim |
| `/usr/local/lib/x86sim-<user>/unshare`, `/etc/apparmor.d/x86sim-<user>-unshare` | user namespaces for that user only |
| `/etc/systemd/system/<SLICE>` | the memory cap |
| `/usr/local/lib/irw-x86sim/lib.sh` | configuration and sandbox, shared by the scripts below |
| `/usr/local/sbin/irw-x86sim-guard`, `irw-x86sim-idle-stop` | the guard, the idle stop |
| `/usr/local/bin/sx`, `sx-bg`, `sx-run`, `sx-sample` | x86sim by hand, inside the same sandbox |
| `/var/lib/irw-x86sim/locks` | one lock file per device |
| `~<user>/x86sim/`, `~<user>/.local/share/x86sim/` | x86sim (pinned version), the runtime, the devices |

`sudo host/x86sim/uninstall.sh` stops everything and removes those files. `--purge` also deletes the user and its
home (tens of GB).

Pick `SIM_UID` with care if the machine runs containers: a container's processes that run under the same number
could be signalled by x86sim.

### By hand

```sh
sx device list                         # x86sim, as the dedicated user
sx --phone phone1 screenshot shot.png  # paths are that user's
python3 -m irw x86sim status           # devices, poses, locks and who holds them, slice, guard, timer
python3 -m irw x86sim stop             # stop the devices now, if no call holds them
sx-sample ./measure                    # memory and CPU of the slice every 2 s, as CSV
```

### Sharing devices with another tool

If another script already drives these devices, give each device that script's unit name and lock file
(`UNIT_<device>`, `LOCK_<device>`, `WHO_<device>`). Then neither ever drives a device the other holds, and a call
reuses a device the other booted. List in `STALE_MARKERS` the files where that tool remembers what it installed:
after each install here they are removed, so it installs its own build again.

## Limits

- One device per session, so a run needs as many local devices as its manifest has sessions (`--session` runs one).
- Pose changes cost a device restart (~30 s). Keep one device per pose and the runs stay warm.
- x86sim leaves helpers shared by every device (the GPU helper, Darling's namespace) in the unit of the first
  device it started. A device that must restart while another runs boots in a unit next to its own rather than
  killing those helpers.
- Rendering is close to the Mac but not identical. On one app, 107 of 126 screenshots of a full pass were under 1 %
  of pixels from the Mac's. Most of the rest were scrolling that had not finished, different media in the build,
  or a map at another zoom.
- No `log show` predicates, no display choice, no re-signing (see the table above).
