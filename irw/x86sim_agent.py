"""The sandbox side of the x86sim backend: everything that touches x86sim or its devices runs here.

This file runs as the dedicated, unprivileged user that owns x86sim (docs/local-linux.md), inside the memory
slice, never as the caller and never as root. The caller ships it, with capture.py, into that user's state
directory and starts it through `systemd-run --uid`. It only uses the standard library.

    python3 -I -c '<bootstrap>' CODE_DIR X86SIM STATE_DIR COMMAND [ARGS...]

Each command prints progress lines, then one JSON object on its last line: {"ok": true, ...} or
{"ok": false, "error": "..."}. Bulk data goes through tar on stdin or stdout.
"""
import glob
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tarfile
import time

from .capture import capture_session, png_size

X86SIM = STATE = None


def x(*args, timeout=120, check=False, out=None):
    """Run x86sim; return (exit status, output)."""
    try:
        r = subprocess.run([X86SIM, *args], stdout=out or subprocess.PIPE, stderr=subprocess.STDOUT,
                           stdin=subprocess.DEVNULL, text=True, timeout=timeout)
        code, text = r.returncode, (r.stdout or "") if not out else ""
    except subprocess.TimeoutExpired:
        code, text = 124, f"no answer in {timeout} s"
    if check and code != 0:
        raise RuntimeError(f"x86sim {' '.join(args[:4])} failed ({code}): {text.strip()[-400:]}")
    return code, text


def say(text):
    print(text, flush=True)


def device_path(device):
    code, text = x("device", "path", device, timeout=60)
    path = text.strip().splitlines()[-1] if code == 0 and text.strip() else ""
    return path if path and os.path.isdir(path) else None


def read(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def angle_of(path):
    """The hinge angle x86sim keeps for a foldable device, or None for a device without a hinge."""
    value = read(os.path.join(path, "data", "hinge"))
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def load_json(path):
    with open(path) as f:
        return json.load(f)


def marker_path(device):
    return os.path.join(STATE, "devices", device + ".json")


def installed_marker(device, bundle_id):
    """What was installed on the device by this backend, if it is still the app on the device.

    The marker records where the device put the bundle and when: any later install, by anyone, moves or
    rewrites it, and the marker no longer counts."""
    try:
        with open(marker_path(device)) as f:
            marker = json.load(f)
    except (OSError, ValueError):
        return None
    code, text = x("--phone", device, "get_app_container", bundle_id, "app", timeout=60)
    where = text.strip().splitlines()[-1] if code == 0 and text.strip() else ""
    try:
        stamp = os.stat(os.path.join(where, "Info.plist")).st_mtime_ns
    except OSError:
        return None
    return marker if marker.get("app_path") == where and marker.get("stamp") == stamp else None


# ---- commands

def cmd_devices(*devices):
    """Each device from its folder alone (nothing asked of a running device): model, runtime, hinge angle."""
    out = {}
    for d in devices:
        path = device_path(d)
        out[d] = {"exists": False} if not path else {
            "exists": True, "model": read(os.path.join(path, "model"), ""), "runtime": read(os.path.join(path, "runtime"), ""),
            "angle": angle_of(path)}
    return {"devices": out}


def cmd_state(key, *devices):
    """As `devices`, and is each one up, is the app staged (and installed). Asks the devices: hold their locks."""
    staged = os.path.isfile(os.path.join(STATE, "apps", key, "meta.json")) if key != "-" else False
    meta = load_json(os.path.join(STATE, "apps", key, "meta.json")) if staged else None
    out = cmd_devices(*devices)["devices"]
    for d, st in out.items():
        if st["exists"]:
            st["up"] = x("--phone", d, "app-state", timeout=60)[0] == 0
            st["installed"] = bool(st["up"] and meta and (installed_marker(d, meta["bundle_id"]) or {}).get("key") == key)
    return {"devices": out, "staged": staged, "meta": meta}


def safe_members(tar):
    """Regular files and directories only, all inside the directory they go to (read as a stream)."""
    for member in tar:
        name = os.path.normpath(member.name)
        if name.startswith(("/", "..")) or not (member.isfile() or member.isdir()):
            raise RuntimeError(f"refused archive member {member.name!r}")
        yield member


def receive(into):
    """Unpack the tar on stdin into a directory that appears complete or not at all."""
    tmp = f"{into}.tmp-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    options = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tar:
        for member in safe_members(tar):
            tar.extract(member, tmp, **options)
    try:
        os.rename(tmp, into)
    except OSError:
        if not os.path.isdir(into):     # else another call staged the same thing first
            raise
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_receive_app(key):
    receive(os.path.join(STATE, "apps", key))
    return {}


def cmd_receive_call(call):
    receive(os.path.join(STATE, "calls", call))
    return {}


def cmd_send(call, sub="out"):
    """The tar of a call's results on stdout (and nothing else on stdout)."""
    root = os.path.join(STATE, "calls", call, sub)
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
        for base, dirs, files in os.walk(root):
            dirs.sort()
            for f in sorted(files):
                path = os.path.join(base, f)
                if os.path.isfile(path) and not os.path.islink(path):
                    tar.add(path, os.path.relpath(path, root))
    sys.stdout.buffer.flush()
    return None


def cmd_forget(call):
    shutil.rmtree(os.path.join(STATE, "calls", call), ignore_errors=True)
    return {}


def cmd_prune(keep):
    """Keep the `keep` most recently used staged apps, and calls younger than a day."""
    apps = sorted(glob.glob(os.path.join(STATE, "apps", "*")), key=os.path.getmtime, reverse=True)
    for old in apps[int(keep):]:
        shutil.rmtree(old, ignore_errors=True)
    for old in glob.glob(os.path.join(STATE, "calls", "*")):
        if time.time() - os.path.getmtime(old) > 86400:
            shutil.rmtree(old, ignore_errors=True)
    return {}


def frame_of(text):
    """The sequence number of the frame `x86sim wait` last measured, or None when the device had drawn none.

    A wait that ends without what it waited for prints either `no frame`, or the measure of the newest frame as a
    JSON object (`{"bright": 0.2, "dark": 0.1, "sat": 30.1, "seq": 412}`)."""
    lines = text.strip().splitlines()
    try:
        return json.loads(lines[-1]).get("seq") if lines and lines[-1].startswith("{") else None
    except ValueError:
        return None


def cmd_boot_finish(device, status_bar, wait_s="900", no_frame_s="120", slice_s="15"):
    """After `x86sim start`: wait for the home screen, then the settings the Mac runner also applies.

    The wait goes by slices, and after each one the device is either drawing or not. A device that boots draws
    long before its home screen is up, so one that has drawn nothing after `no_frame_s` is not late, it is stuck:
    the answer says so ({"home": false}) and the caller restarts it. A device that draws keeps all of `wait_s`."""
    t = time.time()
    drawn = False
    while True:
        asked = time.time()
        code, text = x("--phone", device, "wait", "home", slice_s, timeout=int(slice_s) + 60)
        if code == 0:
            break
        waited = time.time() - t
        drawn = drawn or frame_of(text) is not None
        said = text.strip()[-300:]
        if not drawn and waited >= float(no_frame_s):
            return {"home": False, "seconds": round(waited, 1), "said": said}
        if waited >= float(wait_s):
            raise RuntimeError(f"{device} did not reach the home screen in {round(waited)} s: {said}")
        if time.time() - asked < 1:     # an answer that did not wait (the device is not there yet): no busy loop
            time.sleep(2)
    if status_bar == "1":
        x("--phone", device, "status_bar", "override", "--time", "9:41", "--batteryState", "charged", "--batteryLevel", "100",
          "--wifiBars", "3", "--cellularMode", "notSupported")
    # the keyboard's "slide to type" tip, as on the Mac (runner.boot)
    x("--phone", device, "spawn", "defaults", "write", "com.apple.Preferences", "DidShowContinuousPathIntroduction", "-bool", "true", timeout=60)
    for domain in ("com.apple.keyboard.preferences", "com.apple.keyboard.ContinuousPath"):
        x("--phone", device, "spawn", "defaults", "write", domain, "KeyboardContinuousPathEnabled", "-bool", "false", timeout=60)
    return {"home": True, "home_seconds": round(time.time() - t, 1)}


def screen_size(device, name):
    os.makedirs(os.path.join(STATE, "devices"), exist_ok=True)
    path = os.path.join(STATE, "devices", f"{device}-{name}.png")
    x("--phone", device, "screenshot", path, timeout=90)
    size = png_size(path)
    big = os.path.exists(path) and os.path.getsize(path) > 100_000
    return size, big


def cmd_pose(device, commands_json, settle="10"):
    """Apply the session's hinge and orientation commands (x86sim argument lists) at the home screen.

    A foldable that changes screens is checked: the screenshot must change size and show something (a black
    frame is a few kilobytes) before the app is launched on it."""
    commands = json.loads(commands_json)
    path = device_path(device)
    before_angle = angle_of(path) if path else None
    before, _ = screen_size(device, "before")
    for args in commands:
        code, text = x("--phone", device, *args, timeout=60)
        say(f"{device}: {' '.join(args)}: {text.strip()[-200:] or code}")
        if code != 0:
            raise RuntimeError(f"{device}: {' '.join(args)} failed: {text.strip()[-300:]}")
    time.sleep(float(settle))      # a hinge move returns at once and takes its time; the screen switches after it
    after_angle = angle_of(path) if path else None
    crossed = before_angle is not None and after_angle is not None and (before_angle > 90) != (after_angle > 90)
    size, big = screen_size(device, "after")
    deadline = time.time() + 60
    while crossed and (size == before or not big) and time.time() < deadline:
        time.sleep(3)
        size, big = screen_size(device, "after")
    if crossed and (size == before or not big):
        raise RuntimeError(f"{device}: the screen did not switch after the hinge moved ({before} -> {size})")
    return {"angle": after_angle, "size": list(size)}


def cmd_install(device, key):
    """Install the staged app unless this exact build is already the one on the device."""
    folder = os.path.join(STATE, "apps", key)
    meta = load_json(os.path.join(folder, "meta.json"))
    bundle = meta["bundle_id"]
    marker = installed_marker(device, bundle)
    if marker and marker.get("key") == key:
        return {"installed": False}
    t = time.time()
    x("--phone", device, "terminate", bundle, timeout=60)
    app = os.path.join(folder, meta["app"])
    code, text = x("--phone", device, "install", app, timeout=900)
    # the install command can report a failure for an app it did install: the device decides
    listed = x("--phone", device, "listapps", timeout=120)[1]
    if bundle not in listed:
        raise RuntimeError(f"{device}: install failed ({code}): {text.strip()[-400:]}")
    where = x("--phone", device, "get_app_container", bundle, "app", timeout=60)[1].strip().splitlines()[-1]
    os.makedirs(os.path.join(STATE, "devices"), exist_ok=True)
    with open(marker_path(device), "w") as f:
        json.dump({"key": key, "bundle_id": bundle, "app_path": where,
                   "stamp": os.stat(os.path.join(where, "Info.plist")).st_mtime_ns}, f)
    # other tools that remember what they installed on this device: forget it, so they install again
    for pattern in meta.get("stale_markers", []):
        stale = pattern.replace("{device}", device)
        if os.path.lexists(stale):
            os.remove(stale)
    os.utime(folder)
    return {"installed": True, "seconds": round(time.time() - t, 1)}


def cmd_session(call):
    """One session, as the Mac runner does it (runner.Run.session): seed, launch, capture every step."""
    base = os.path.join(STATE, "calls", call)
    with open(os.path.join(base, "call.json")) as f:
        c = json.load(f)
    device, bundle, m, name = c["device"], c["bundle_id"], c["manifest"], c["session"]
    out = os.path.join(base, "out")
    os.makedirs(os.path.join(out, "logs"), exist_ok=True)
    code, text = x("--phone", device, "get_app_container", bundle, "data", timeout=60)
    data = text.strip().splitlines()[-1] if code == 0 and text.strip() else ""
    if not os.path.isdir(data):
        raise RuntimeError(f"no data container for {bundle} on {device}: {text.strip()[-300:]}")
    x("--phone", device, "terminate", bundle, timeout=60)
    signal_dir = os.path.join(data, m["signals"]["dir"])
    shutil.rmtree(signal_dir, ignore_errors=True)
    os.makedirs(signal_dir)
    for i, e in enumerate(m["seed"]):
        dest = os.path.join(data, e["to"])
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(os.path.join(base, "seed", str(i)), dest)
    for args in c.get("orientation", []):
        x("--phone", device, *args, timeout=60)
    launch = ["--phone", device, "launch", "--oslog"]
    for k, v in c["env"].items():
        launch += ["--env", f"{k}={v}"]
    t = time.time()
    code, text = x(*launch, bundle, timeout=120)
    say(f"{name}: launch {text.strip()[-200:] or code}")

    def alive():
        rc, state = x("--phone", device, "app-state", bundle, timeout=60)
        first = state.strip().splitlines()[0] if state.strip() else ""
        if rc == 0 and "not running" in first:
            last = [line.strip() for line in state.splitlines() if "last exit" in line]
            return "the app is not running" + (f" ({last[0]})" if last else "")
        return None

    def screenshot(path):
        x("--phone", device, "screenshot", path, timeout=90)
    try:
        result = capture_session(name, signal_dir, out, screenshot, m, report=say, alive=alive)
    finally:
        with open(os.path.join(out, "logs", f"app-{name}.txt"), "w") as f:
            # x86sim hands out the last lines of the app's os_log: enough of them for the whole run (log_lines)
            x("--phone", device, "logs", bundle, "--lines", str(m["x86sim"]["log_lines"]), timeout=600, out=f)
        x("--phone", device, "terminate", bundle, timeout=60)
    result["launch_to_end"] = round(time.time() - t, 1)
    with open(os.path.join(out, "result.json"), "w") as f:
        json.dump(result, f, ensure_ascii=False)
    return {"captured": sum(1 for s in result["steps"] if s.get("file")), "steps": len(result["steps"])}


COMMANDS = {
    "devices": cmd_devices, "state": cmd_state, "receive-app": cmd_receive_app, "receive-call": cmd_receive_call, "send": cmd_send,
    "forget": cmd_forget, "prune": cmd_prune, "boot-finish": cmd_boot_finish, "pose": cmd_pose,
    "install": cmd_install, "session": cmd_session,
}


def main(argv):
    global X86SIM, STATE
    X86SIM, STATE, command, args = argv[0], argv[1], argv[2], argv[3:]
    os.umask(0o027)
    try:
        result = COMMANDS[command](*args)
    except Exception as e:      # the caller reads one line, whatever happened
        if command == "send":
            raise
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}), flush=True)
        return 1
    if result is not None:
        print(json.dumps({"ok": True, **result}), flush=True)
    return 0


def stage_meta(app_dir, extra=None):
    """meta.json for a staged app, written by the caller before sending it."""
    with open(os.path.join(app_dir, "Info.plist"), "rb") as f:
        info = plistlib.load(f)
    return {"app": os.path.basename(app_dir.rstrip("/")), "bundle_id": info["CFBundleIdentifier"],
            "executable": info.get("CFBundleExecutable", ""), **(extra or {})}
