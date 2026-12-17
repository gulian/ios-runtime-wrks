"""The x86sim backend of `irw run`: the same payload, run on a Linux machine instead of a Mac.

x86sim (https://github.com/x86sim/x86sim) runs Apple's iOS simulator runtime on x86-64 Linux. It is third-party
code, so it never runs as the caller: every command that touches it goes through `systemd-run --uid` as a dedicated
unprivileged user, inside a memory-capped slice, with the human users' home directories hidden. This file is the
caller's side: plan the run, lock devices, boot or reuse them, stage the app, collect results. irw/x86sim_agent.py
is the side that runs as that user. Host setup, configuration and the security model: docs/local-linux.md.
"""
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile

from . import capture
from .runner import Run, sh

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = "/etc/irw/x86sim.conf"
AGENT_FILES = ("__init__.py", "capture.py", "x86sim_agent.py")
BOOT = "import sys; sys.path.insert(0, sys.argv[1]); from irw.x86sim_agent import main; sys.exit(main(sys.argv[2:]))"

DEFAULTS = {
    "SIM_USER": "irwsim",
    "SIM_HOME": "/home/${SIM_USER}",
    "X86SIM": "${SIM_HOME}/bin/x86sim",
    "STATE_DIR": "${SIM_HOME}/irw",
    "MODEL": "iPhone 17",
    "DEVICES": "phone1",
    "SLICE": "irw-x86sim.slice",
    "UNIT_PREFIX": "irw-x86sim",
    "UNIT_MEMORY_MAX": "12G",
    "GUARD": "/usr/local/sbin/irw-x86sim-guard",
    "GUARD_UNIT": "irw-x86sim-guard",
    "START_MIN_AVAILABLE_MB": "8192",
    "IDLE_MINUTES": "15",
    "BOOT_NO_FRAME_SECONDS": "120",
    "IDLE_STOP": "/usr/local/sbin/irw-x86sim-idle-stop",
    "IDLE_UNIT": "irw-x86sim-idle",
    "LOCK_DIR": "/var/lib/irw-x86sim/locks",
    "KEEP_APPS": "2",
    "STALE_MARKERS": "",
}


class SetupError(RuntimeError):
    pass


# ---- configuration: a shell-style KEY=VALUE file, also read by the host scripts

def parse_config(text, defaults=DEFAULTS):
    """KEY=VALUE lines, # comments, optional quotes, ${KEY} expanded from what is already known."""
    raw = dict(defaults)
    order = list(defaults)
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        raw[key] = value
        if key not in order:
            order.append(key)
    cfg = {}
    for key in order:
        value = raw[key]
        for _ in range(5):
            for k, v in cfg.items():
                value = value.replace("${" + k + "}", v)
        cfg[key] = value
    return cfg


def load_config(path=None, environ=os.environ):
    path = path or environ.get("IRW_X86SIM_CONFIG") or CONFIG
    try:
        with open(path) as f:
            return parse_config(f.read()), path
    except FileNotFoundError:
        raise SetupError(f"{path} does not exist: the x86sim backend is not set up on this machine "
                         "(host/x86sim/install.sh, docs/local-linux.md)")


def devices_of(cfg):
    return cfg["DEVICES"].split()


def device_unit(cfg, d):
    return cfg.get("UNIT_" + d) or f"{cfg['UNIT_PREFIX']}-{d}"


def device_lock(cfg, d):
    lock = cfg.get("LOCK_" + d) or os.path.join(cfg["LOCK_DIR"], d + ".lock")
    return lock, cfg.get("WHO_" + d) or lock + ".who"


def human_homes(sim_user, passwd="/etc/passwd"):
    """Home directories of the machine's people: the sandbox does not see them."""
    homes = []
    try:
        with open(passwd) as f:
            for line in f:
                p = line.rstrip("\n").split(":")
                if len(p) >= 7 and p[0] != sim_user and p[2].isdigit() and 1000 <= int(p[2]) < 65534 and p[5] not in ("/", ""):
                    homes.append(p[5])
    except OSError:
        pass
    return sorted(set(homes))


def sandbox(cfg, argv, unit=None, wait=True, keep_alive=False, hide=()):
    """The command that runs argv as the sandbox user: never the caller, never root.

    wait: block until it ends, with stdin and stdout passed through. keep_alive: the unit stays up after argv
    returns (x86sim leaves a device running inside the unit that started it)."""
    home, user = cfg["SIM_HOME"], cfg["SIM_USER"]
    cmd = ["sudo", "-n", "systemd-run", "--quiet", "--collect", f"--slice={cfg['SLICE']}",
           f"--uid={user}", f"--gid={cfg.get('SIM_GROUP') or user}",
           "-p", f"WorkingDirectory={home}", "-p", f"Environment=HOME={home}",
           "-p", f"Environment=XDG_RUNTIME_DIR={home}/.run", "-p", f"Environment=PATH={home}/bin:/usr/local/bin:/usr/bin:/bin",
           "-p", f"MemoryMax={cfg['UNIT_MEMORY_MAX']}", "-p", "MemorySwapMax=0"]
    for path in hide:
        cmd += ["-p", f"InaccessiblePaths=-{path}"]
    if unit:
        cmd.append(f"--unit={unit}")
    if wait:
        cmd += ["--wait", "--pipe"]
    if keep_alive:
        argv = ["/bin/sh", "-c", 'p="$1"; shift; "$p" "$@"; echo "exit $?"; exec sleep infinity', "sh", *argv]
    return cmd + list(argv)


# ---- the manifest, as this backend reads it

def wanted_angle(session):
    """Where the session's hinge commands leave the hinge; a session without any is folded, as on the Mac."""
    angle = 0.0
    for c in session["hinge"]:
        p = c.split()
        if p[0] == "angle":
            angle = float(p[1])
        elif p[0] == "sweep":
            angle = float(p[2])
    return angle


def hinge_commands(session, current):
    """x86sim argument lists that take the hinge from `current` to where the session wants it."""
    out, at = [], current
    for c in session["hinge"]:
        p = c.split()
        if p[0] == "angle":
            out.append(["raw", f"hinge {p[1]}"])
            at = float(p[1])
        elif p[0] == "sweep":
            if abs(at - float(p[1])) > 0.5:
                out.append(["raw", f"hinge {p[1]} 0"])
            out.append(["raw", f"hinge {p[2]} {p[3]}"])
            at = float(p[2])
    if abs(at - wanted_angle(session)) > 0.5 or (not session["hinge"] and abs(current) > 0.5):
        out.append(["raw", f"hinge {wanted_angle(session):g} 800"])
    return out


def orientation_commands(session):
    return [["orientation", c.split()[1]] for c in session["hinge"] if c.startswith("orientation ")]


def session_env(m, s):
    """The app's environment for a session, and the variables left out on purpose (manifest x86sim.skip_env)."""
    env, skipped = {}, []
    for k, v in {**m["env"], **s["env"]}.items():
        if k in m["x86sim"]["skip_env"]:
            skipped.append(k)
        else:
            env[k] = v.replace("{session}", s["name"])
    return env, skipped


def not_honoured(m):
    """What the Mac runner does with this manifest and this backend does not, each said once."""
    notes = []
    if m["xcode"] != "default":
        notes.append(f"xcode: {m['xcode']!r} has no meaning here (x86sim has no Xcode)")
    if m["resign"]:
        notes.append("resign: not done (no codesign on Linux); x86sim installs the bundle as it is, converting device builds")
    if m["logs"]:
        notes.append("logs: `log show` predicates are not applied; logs/app-<session>.txt holds the app's os_log "
                     "(when the app dies, done in index.json gives its last exit)")
    if m["layers"]:
        notes.append("layers: not fetched; their files must already be in the payload")
    for s in m["sessions"]:
        if s["display"]:
            notes.append(f"session {s['name']}: display {s['display']!r} cannot be chosen; x86sim captures the screen in use "
                         "(the inner screen of an open foldable)")
        for k in session_env(m, s)[1]:
            notes.append(f"session {s['name']}: env {k} not passed to the app (x86sim.skip_env)")
    return notes


def assign(sessions, states, devices):
    """{session name: device}: a device already in the session's pose first, in config order."""
    free, out = [d for d in devices if states.get(d, {}).get("exists")], {}
    for s in sessions:
        want = wanted_angle(s)

        def score(d):
            st = states[d]
            same = st.get("angle") is None or abs(st["angle"] - want) < 1
            return (not same, devices.index(d))
        if not free:
            raise SetupError(f"{len(sessions)} session(s) for {len(devices)} local device(s): add devices (DEVICES in the "
                             "configuration) or run fewer sessions (--session)")
        best = min(free, key=score)
        out[s["name"]] = best
        free.remove(best)
    return out


def matching_devices(m, states, devices):
    """The configured devices of a model the manifest asks for (first name that has any), on a matching runtime."""
    def version(d):     # runtimes/ios-27.2-24B91016s-arm64
        parts = states[d].get("runtime", "").split("-")
        return parts[1] if len(parts) > 1 else ""
    for name in m["device"]:
        hits = [d for d in devices if states.get(d, {}).get("model") == name]
        if m["runtime"] != "latest":
            hits = [d for d in hits if version(d) == m["runtime"] or version(d).startswith(m["runtime"] + ".")]
        if hits:
            return name, hits
    models = sorted({st.get("model") for st in states.values() if st.get("model")})
    raise SetupError(f"none of the requested devices ({', '.join(m['device'])}) is set up here; local devices: "
                     f"{', '.join(models) or 'none'}")


# ---- the app: a key that changes with anything that changes the installed bundle

def tree_hash(h, root):
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files + [d for d in dirs if os.path.islink(os.path.join(base, d))]):
            path = os.path.join(base, name)
            rel = os.path.relpath(path, root)
            if os.path.islink(path):
                h.update(f"L {rel} {os.readlink(path)}\n".encode())
                continue
            h.update(f"F {rel} {os.stat(path).st_mode & 0o111}\n".encode())
            with open(path, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)


def app_key(payload, m):
    h = hashlib.sha256(b"irw-x86sim 1\n")
    src = os.path.join(payload, m["app"])
    if os.path.isdir(src):
        tree_hash(h, src)
    else:
        with open(src, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
    for o in m["overlays"]:
        h.update(json.dumps(o, sort_keys=True).encode())
        with open(os.path.join(payload, o["archive"]), "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
    return h.hexdigest()[:16]


def unpack_app(payload, rel, work):
    """The .app, copied or extracted into the work directory (a zip without losing executable bits)."""
    src, dest = os.path.join(payload, rel), os.path.join(work, "app")
    os.makedirs(dest)
    if os.path.isdir(src):
        shutil.copytree(src, os.path.join(dest, os.path.basename(src.rstrip("/"))), symlinks=True)
    elif src.endswith(".zip"):
        with zipfile.ZipFile(src) as z:
            for info in z.infolist():
                path = z.extract(info, dest)
                mode = info.external_attr >> 16
                if mode & 0o777 and not info.is_dir():
                    os.chmod(path, mode & 0o777)
    else:
        sh("tar", "-xf", src, "-C", dest, timeout=600, check=True)
    apps = sorted(p for p in (os.path.join(dest, n) for n in os.listdir(dest)) if p.endswith(".app")) or \
        sorted(os.path.join(dest, a, n) for a in os.listdir(dest) if os.path.isdir(os.path.join(dest, a))
               for n in os.listdir(os.path.join(dest, a)) if n.endswith(".app"))
    if len(apps) != 1:
        raise RuntimeError(f"app: expected exactly one .app, found {len(apps)}")
    return apps[0]


def safe_extract(stream, dest):
    """Results coming back from the sandbox: regular files and directories under dest, nothing else."""
    names = []
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            name = os.path.normpath(member.name)
            if name.startswith(("/", "..")) or os.path.isabs(name) or not (member.isfile() or member.isdir()):
                raise RuntimeError(f"refused result entry {member.name!r}")
            path = os.path.join(dest, name)
            if member.isdir():
                os.makedirs(path, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with tar.extractfile(member) as src, open(path, "wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
            names.append(name)
    return names


def available_mb():
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    return 0


class DeviceLock:
    """One lock file per device, held for a whole call. The kernel drops it if the process dies."""

    def __init__(self, path, who):
        self.path, self.who, self.f = path, who, None

    def acquire(self, label, holder, report, blocking=True):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.f = open(self.path, "a")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                with open(self.who) as w:
                    by = w.read().strip() or "another call"
            except OSError:
                by = "another call"
            if not blocking:
                self.f.close()
                self.f = None
                return False
            report(f"{label}: busy, held by {by}; waiting")
            t = time.time()
            fcntl.flock(self.f, fcntl.LOCK_EX)
            report(f"{label}: free after {round(time.time() - t)} s of waiting")
        if holder:
            try:
                with open(self.who, "w") as w:
                    w.write(holder + "\n")
            except OSError:
                pass
        return True

    def release(self):
        if self.f:
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()
            self.f = None


class Host:
    """Commands as the sandbox user (through the agent), and the few root ones (systemd units)."""

    def setup_host(self, config=None):
        self.cfg, self.config_path = load_config(config)
        self.hide = human_homes(self.cfg["SIM_USER"])

    def agent(self, command, *args, unit=None, stdin=None, stream=False, timeout=3600):
        """Run an agent command as the sandbox user; return its JSON answer."""
        argv = ["python3", "-I", "-c", BOOT, self.code_dir, self.cfg["X86SIM"], self.cfg["STATE_DIR"], command, *args]
        p = subprocess.Popen(sandbox(self.cfg, argv, unit=unit, hide=self.hide), stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if stdin:
            feeder = threading.Thread(target=self._feed, args=(p, stdin))
            feeder.start()
        errors = []
        reader = threading.Thread(target=lambda: errors.append(p.stderr.read()))
        reader.start()
        last = ""
        for line in p.stdout:
            line = line.rstrip("\n")
            if line.startswith("{"):
                last = line
            elif line and stream:
                self.log(line)
        p.wait(timeout=timeout)
        reader.join()
        if stdin:
            feeder.join()
        try:
            answer = json.loads(last)
        except ValueError:
            raise RuntimeError(f"x86sim agent {command}: no answer (exit {p.returncode}): {(errors[0] if errors else '').strip()[-600:]}")
        if not answer.get("ok"):
            raise RuntimeError(f"x86sim agent {command}: {answer.get('error')}")
        return answer

    @staticmethod
    def _feed(p, write):
        try:
            with p.stdin.buffer if hasattr(p.stdin, "buffer") else p.stdin as raw:
                write(raw)
        except BrokenPipeError:
            pass

    def ship_code(self):
        """The agent and the capture loop, copied where the sandbox user can run them (once per version)."""
        h, buf = hashlib.sha256(), io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name in AGENT_FILES:
                with open(os.path.join(HERE, name), "rb") as f:
                    data = f.read()
                h.update(name.encode() + b"\0" + data)
                info = tarfile.TarInfo("irw/" + name)
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
        self.code_dir = os.path.join(self.cfg["STATE_DIR"], "code", h.hexdigest()[:12])
        script = 'd="$1"; if [ -d "$d" ]; then cat > /dev/null; else mkdir -p "$d.$$" && tar -xf - -C "$d.$$" && ' \
                 '{ mv "$d.$$" "$d" 2> /dev/null || rm -rf "$d.$$"; }; fi'
        r = subprocess.run(sandbox(self.cfg, ["/bin/sh", "-c", script, "sh", self.code_dir], hide=self.hide),
                           input=buf.getvalue(), capture_output=True, timeout=120)
        if r.returncode != 0:
            message = r.stderr.decode(errors="replace").strip()
            if "password" in message:
                raise SetupError("the x86sim backend runs `sudo -n systemd-run`: sudo must not ask for a password "
                                 "(docs/local-linux.md)")
            raise SetupError(f"cannot reach the sandbox user {self.cfg['SIM_USER']!r}: {message[-400:]}")

    def x86sim(self, *args, timeout=600):
        r = subprocess.run(sandbox(self.cfg, [self.cfg["X86SIM"], *args], hide=self.hide), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()

    def root(self, *args, timeout=120):
        return subprocess.run(["sudo", "-n", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)

    def unit_active(self, unit):
        return subprocess.run(["systemctl", "is-active", "-q", unit], stdin=subprocess.DEVNULL).returncode == 0


class X86simRun(Host, Run):
    def __init__(self, payload, out, only=None, config=None):
        self.setup_host(config)
        Run.__init__(self, payload, out, only)
        self.locks, self.devices, self.detail, self.notes, self.logs = [], {}, {}, [], {}
        self.call = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"

    def work_parent(self):
        # an app with its resources can weigh hundreds of megabytes: not in a RAM-backed /tmp
        base = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "irw")
        os.makedirs(base, exist_ok=True)
        return base

    # ---- preparing

    def prepare(self):
        m, t = self.m, time.time()
        self.ship_code()
        code, version = self.x86sim("--version", timeout=120)
        self.log(f"x86sim backend: {version.splitlines()[0] if version else 'version unknown'}, config {self.config_path}, "
                 f"{available_mb()} MB available")
        self.notes = not_honoured(m)
        for note in self.notes:
            self.log("not honoured: " + note, public=True)
        failed = subprocess.run(["systemctl", "--failed", "--no-legend", "--plain"], capture_output=True, text=True).stdout.strip()
        if failed:
            raise SetupError("a systemd unit is in failed state, the memory guard would stop everything:\n" + failed)
        devices = devices_of(self.cfg)
        self.key = app_key(self.payload, m)
        states = self.agent("devices", *devices)
        model, usable = matching_devices(m, states["devices"], devices)
        plan = assign(m["sessions"], {d: states["devices"][d] for d in usable}, usable)
        self.log(f"device: {model}, " + ", ".join(f"{s} on {d}" for s, d in plan.items()))

        # one lock per device, always taken in configuration order
        holder = f"pid {os.getpid()} since {time.strftime('%H:%M:%S')}, irw run {os.path.abspath(self.payload)} " \
                 f"({', '.join(plan)})"
        for d in [d for d in devices if d in plan.values()]:
            lock = DeviceLock(*device_lock(self.cfg, d))
            lock.acquire(f"device {d}", holder, lambda text: self.log(text, public=True))
            self.locks.append(lock)
        t_locked = time.time()
        # the devices may have changed while we waited
        states = self.agent("state", self.key, *plan.values())
        staged, meta = states["staged"], states["meta"]
        self.guard()
        for d in plan.values():
            self.root("systemctl", "stop", f"{self.cfg['UNIT_PREFIX']}-session-{d}")
        self.plan = plan
        by_name = {s["name"]: s for s in m["sessions"]}
        staged_event = threading.Event()
        if staged:
            staged_event.set()
            self.bundle_id = meta["bundle_id"]

        def stage():
            try:
                if not staged:
                    self.stage_app()
            finally:
                staged_event.set()

        jobs = {"app": stage}
        for name, d in plan.items():
            jobs["device " + d] = (lambda s=by_name[name], d=d: self.ready_device(d, s, states["devices"][d], staged_event))
        self.parallel(jobs)
        self.timings["locks"] = round(t_locked - t, 1)
        self.timed("prepare", t)
        for name, d in plan.items():
            self.log(f"{d} ({name}): " + ", ".join(f"{k} {v}" for k, v in self.detail[d].items()), public=True)

    def guard(self):
        if not self.unit_active(self.cfg["GUARD_UNIT"]):
            if not os.path.exists(self.cfg["GUARD"]):
                raise SetupError(f"the memory guard {self.cfg['GUARD']} is not installed (host/x86sim/install.sh)")
            r = self.root("systemd-run", "--quiet", "--collect", f"--unit={self.cfg['GUARD_UNIT']}", self.cfg["GUARD"])
            if r.returncode != 0:
                raise SetupError(f"cannot start the memory guard: {r.stderr.strip()}")

    def stage_app(self):
        m = self.m
        app = unpack_app(self.payload, m["app"], self.work)
        for o in m["overlays"]:
            into = os.path.join(app, o["into"])
            os.makedirs(into, exist_ok=True)
            cmd = ["tar", "-xf", os.path.join(self.payload, o["archive"]), "-C", into]
            if o["strip"]:
                cmd += ["--strip-components", str(o["strip"])]
            if o["member"]:
                cmd.append(o["member"])
            sh(*cmd, timeout=900, check=True)
        from .x86sim_agent import stage_meta
        meta = stage_meta(app, {"stale_markers": self.cfg["STALE_MARKERS"].split()})
        self.bundle_id = meta["bundle_id"]

        def write(raw):
            with tarfile.open(fileobj=raw, mode="w|") as tar:
                tar.add(app, meta["app"])
                data = json.dumps(meta).encode()
                info = tarfile.TarInfo("meta.json")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        t = time.time()
        self.agent("receive-app", self.key, stdin=write)
        self.timings["stage"] = round(time.time() - t, 1)

    def boot(self, d):
        """Start the device and wait for its home screen. A device that draws nothing is restarted, once."""
        limit = self.cfg["BOOT_NO_FRAME_SECONDS"]
        for restarted in (False, True):
            self.available_wait()
            self.x86sim("stop", d, timeout=300)
            unit = self.free_unit(d)
            r = subprocess.run(sandbox(self.cfg, [self.cfg["X86SIM"], "start", d], unit=unit, wait=False, keep_alive=True,
                                       hide=self.hide), capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                raise RuntimeError(f"{d}: cannot start its unit {unit}: {r.stderr.strip()}")
            answer = self.agent("boot-finish", d, "1" if self.m["status_bar"] else "0", "900", limit)
            if answer["home"]:
                return {**answer, "restarted": restarted}
            if not restarted:
                self.log(f"{d}: no frame {answer['seconds']:g} s after its start ({answer['said'] or 'nothing said'}), "
                         "restarting it once", public=True)
        raise RuntimeError(f"{d}: no frame after a restart either, {answer['seconds']:g} s after its second start "
                           f"(BOOT_NO_FRAME_SECONDS={limit}): {answer['said']}")

    def free_unit(self, d):
        """A unit name to boot the device in. x86sim leaves helpers shared by every device (the GPU helper,
        Darling's namespace) in the unit of the first device started: a unit that still holds anything besides
        its own `sleep` after the device stopped is left alone, and the device boots in a unit beside it."""
        base = device_unit(self.cfg, d)
        for unit in [base] + [f"{base}-{k}" for k in range(2, 10)]:
            if not self.unit_active(unit):
                self.root("systemctl", "reset-failed", unit)
                return unit
            if not self.unit_extra_processes(unit):
                self.root("systemctl", "stop", unit)
                return unit
        raise RuntimeError(f"{d}: no free unit name next to {base}")

    def unit_extra_processes(self, unit):
        out = subprocess.run(["systemctl", "show", "-p", "ControlGroup", "-p", "MainPID", unit + ".service"],
                             capture_output=True, text=True).stdout
        show = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        main, group = show.get("MainPID", ""), show.get("ControlGroup", "")
        if not group:
            return []
        try:
            with open(f"/sys/fs/cgroup{group}/cgroup.procs") as f:
                return [pid for pid in f.read().split() if pid != main]
        except OSError:
            return ["unknown"]

    def available_wait(self, limit=600):
        """Wait for memory before a boot (START_MIN_AVAILABLE_MB). Returns True."""
        need, t = int(self.cfg["START_MIN_AVAILABLE_MB"]), time.time()
        while available_mb() < need:
            if time.time() - t > limit:
                raise RuntimeError(f"only {available_mb()} MB available after {limit} s, {need} MB needed to boot a device")
            self.log(f"{available_mb()} MB available, waiting for {need} MB before booting", public=True)
            time.sleep(30)
        return True

    def ready_device(self, d, s, state, staged_event):
        detail, t = {}, time.time()
        warm = bool(state.get("up"))
        angle = state.get("angle")
        want = wanted_angle(s)
        foldable = angle is not None
        if warm and foldable and abs(angle - want) >= 1:
            # a foldable changes pose on a freshly booted device, at its home screen (unfolding over a running
            # app leaves the inner screen black)
            detail["restart for the pose"] = True
            warm = False
        if warm:
            detail["boot"] = "warm (already up)"
            if not self.m["status_bar"]:
                self.x86sim("--phone", d, "status_bar", "clear", timeout=120)
        else:
            booted = self.boot(d)
            detail["boot"] = f"cold {round(time.time() - t, 1)} s" + (", restarted once (no frame)" if booted["restarted"] else "")
            state = self.agent("state", "-", d)["devices"][d]
            angle = state.get("angle")
        if foldable and (abs((angle or 0) - want) >= 1 or not warm and s["hinge"]):
            tp = time.time()
            r = self.agent("pose", d, json.dumps(hinge_commands(s, angle or 0)), stream=True)
            detail["pose"] = f"hinge {r['angle']:g} in {round(time.time() - tp, 1)} s, screen {r['size'][0]}x{r['size'][1]}"
        elif s["hinge"] and not foldable:
            self.notes.append(f"session {s['name']}: {d} has no hinge, its hinge commands were not sent")
        staged_event.wait()
        if not getattr(self, "bundle_id", None):
            raise RuntimeError("the app was not staged")
        ti = time.time()
        r = self.agent("install", d, self.key)
        detail["install"] = f"{r['seconds']} s" if r["installed"] else "skipped (same app)"
        detail["ready in"] = f"{round(time.time() - t, 1)} s"
        detail["cold"] = not warm
        self.detail[d] = detail
        self.timings[f"install {d}"] = round(time.time() - ti, 1)

    # ---- running

    def session(self, s):
        m, d = self.m, self.plan[s["name"]]
        env, _ = session_env(m, s)
        call = f"{self.call}-{s['name']}"
        spec = {"device": d, "bundle_id": self.bundle_id, "session": s["name"], "manifest": m, "env": env,
                "orientation": orientation_commands(s)}

        def write(raw):
            with tarfile.open(fileobj=raw, mode="w|") as tar:
                data = json.dumps(spec, ensure_ascii=False).encode()
                info = tarfile.TarInfo("call.json")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
                for i, e in enumerate(m["seed"]):
                    tar.add(os.path.join(self.payload, e["from"]), f"seed/{i}")
        self.agent("receive-call", call, stdin=write)
        try:
            self.agent("session", call, unit=f"{self.cfg['UNIT_PREFIX']}-session-{d}", stream=True)
        finally:
            back = tempfile.mkdtemp(dir=self.work)
            p = subprocess.Popen(sandbox(self.cfg, ["python3", "-I", "-c", BOOT, self.code_dir, self.cfg["X86SIM"],
                                                    self.cfg["STATE_DIR"], "send", call], hide=self.hide),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            safe_extract(p.stdout, back)
            p.wait()
            self.agent("forget", call)
            if os.path.isdir(os.path.join(back, s["name"])):
                shutil.copytree(os.path.join(back, s["name"]), os.path.join(self.out, s["name"]), dirs_exist_ok=True)
            for f in os.listdir(os.path.join(back, "logs")) if os.path.isdir(os.path.join(back, "logs")) else []:
                shutil.copy(os.path.join(back, "logs", f), os.path.join(self.out, "logs", f))
        with open(os.path.join(back, "result.json")) as f:
            result = json.load(f)
        self.check_log(s["name"])
        if s["upright"]:
            self.upright(s, result)
        self.check_steps(result)
        self.results[s["name"]] = result

    def check_log(self, name):
        """Say so when the app logged more than the manifest's x86sim.log_lines: its earliest lines are not kept."""
        path, limit = os.path.join(self.out, "logs", f"app-{name}.txt"), self.m["x86sim"]["log_lines"]
        try:
            with open(path, "rb") as f:
                lines = sum(block.count(b"\n") for block in iter(lambda: f.read(1 << 20), b""))
        except OSError:
            return
        self.logs[name] = {"file": f"logs/app-{name}.txt", "lines": lines}
        if lines >= limit:
            self.logs[name]["cut"] = True
            self.log(f"{name}: the app logged more than {limit} lines, only the last ones are in logs/app-{name}.txt "
                     "(manifest x86sim.log_lines)", public=True)

    def upright(self, s, result):
        """The Mac runner's `upright`: a portrait capture of a landscape window is turned (with Pillow)."""
        keys = self.m["info_keys"]
        todo = [(step, capture.needs_rotation(step["info"], keys, capture.png_size(os.path.join(self.out, step["file"]))))
                for step in result["steps"] if step.get("file")]
        todo = [(step, deg) for step, deg in todo if deg]
        if not todo:
            return
        try:
            from PIL import Image
        except ImportError:
            self.notes.append(f"session {s['name']}: {len(todo)} screenshot(s) left unrotated (upright needs Pillow here)")
            return
        for step, deg in todo:
            path = os.path.join(self.out, step["file"])
            with Image.open(path) as im:
                im.transpose(Image.Transpose.ROTATE_270 if deg == 90 else Image.Transpose.ROTATE_90).save(path)

    # ---- after

    def collect_logs(self):
        pass        # already in logs/, brought back with each session's results

    def index_extra(self):
        return {"backend": "x86sim", "x86sim": {"devices": {n: {"device": d, **self.detail.get(d, {})} for n, d in
                                                            getattr(self, "plan", {}).items()},
                                                "not_honoured": self.notes, "logs": self.logs}}

    def shutdown(self):
        try:
            if getattr(self, "code_dir", None):
                self.agent("prune", self.cfg["KEEP_APPS"])
        except Exception as e:
            self.log(f"prune: {e}")
        if self.locks:
            # re-armed before the locks go: the idle stop only stops devices nobody holds
            self.root("systemctl", "stop", self.cfg["IDLE_UNIT"] + ".timer")
            if os.path.exists(self.cfg["IDLE_STOP"]):
                r = self.root("systemd-run", "--quiet", "--collect", f"--unit={self.cfg['IDLE_UNIT']}",
                              f"--on-active={self.cfg['IDLE_MINUTES']}min", "--timer-property=RemainAfterElapse=no",
                              self.cfg["IDLE_STOP"])
                if r.returncode == 0:
                    self.log(f"devices stay up, stopped after {self.cfg['IDLE_MINUTES']} min without a call", public=True)
                else:
                    self.log(f"idle stop not armed: {r.stderr.strip()}", public=True)
            else:
                self.log(f"idle stop {self.cfg['IDLE_STOP']} not installed: the devices stay up", public=True)
        for lock in self.locks:
            lock.release()
        self.locks = []


class Console(Host):
    def __init__(self):
        self.setup_host()

    def log(self, text, public=False):
        print(text, flush=True)


def command(action):
    """`irw x86sim status|stop`."""
    try:
        c = Console()
    except SetupError as e:
        print(f"error: {e}")
        return 1
    cfg, devices = c.cfg, devices_of(c.cfg)
    locks = {d: DeviceLock(*device_lock(cfg, d)) for d in devices}
    free = {d: locks[d].acquire(d, "", None, blocking=False) for d in devices}
    try:
        return _command(c, action, devices, free, locks)
    finally:
        for lock in locks.values():
            lock.release()


def _command(c, action, devices, free, locks):
    cfg = c.cfg
    if action == "stop":
        busy = [d for d in devices if not free[d]]
        if busy:
            print("in use, nothing stopped: " + ", ".join(busy))
            return 1
        for lock in locks.values():     # the idle stop takes them itself
            lock.release()
        r = subprocess.run(["sudo", "-n", cfg["IDLE_STOP"]], stdin=subprocess.DEVNULL)
        return r.returncode
    print(f"config {c.config_path}: user {cfg['SIM_USER']}, slice {cfg['SLICE']}, devices {' '.join(devices)}")
    show = subprocess.run(["systemctl", "show", "-p", "MemoryCurrent", "-p", "MemoryMax", cfg["SLICE"]], capture_output=True,
                          text=True).stdout.split()
    print(f"slice: {' '.join(show)}; {available_mb()} MB available on the machine")
    print(f"guard {cfg['GUARD_UNIT']}: {'running' if c.unit_active(cfg['GUARD_UNIT']) else 'stopped'}; "
          f"idle stop {cfg['IDLE_UNIT']}.timer: {'armed' if c.unit_active(cfg['IDLE_UNIT'] + '.timer') else 'not armed'}")
    try:
        c.ship_code()
        states = c.agent("devices", *devices)["devices"]
        held = [d for d in devices if free[d] and states[d].get("exists")]
        if held:        # only the devices this command holds are asked anything
            states.update(c.agent("state", "-", *held)["devices"])
    except Exception as e:
        print(f"devices: cannot ask the sandbox ({e})")
        return 1
    for d in devices:
        st = states[d]
        if not st.get("exists"):
            print(f"{d}: does not exist")
            continue
        who = ""
        if not free[d]:
            try:
                with open(device_lock(cfg, d)[1]) as f:
                    who = ", held by " + f.read().strip()
            except OSError:
                who = ", held"
        angle = "" if st.get("angle") is None else f", hinge {st['angle']:g}"
        up = {True: "up", False: "off", None: "in use"}[st.get("up")]
        print(f"{d}: {st['model']}, {st['runtime']}, {up}{angle}{who}")
    return 0
