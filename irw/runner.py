"""The Mac side: boot simulators, install the app, run every session, collect screenshots and logs.

Needs Xcode's command line tools and nothing else (the system Python is enough).
"""
import glob
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback

from . import capture, crypto, report
from .manifest import load

HERE = os.path.dirname(os.path.abspath(__file__))


def sh(*args, timeout=120, env=None, check=False):
    try:
        r = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        r = subprocess.CompletedProcess(list(args), 124, "", f"timed out after {timeout} s")
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:4])} failed ({r.returncode}): {(r.stderr or r.stdout).strip()[-400:]}")
    return r


def join_parts(payload):
    """Files split to fit a git host's size limit come as name.part-000, name.part-001…: put them back together."""
    firsts = sorted(glob.glob(os.path.join(payload, "**", "*.part-000"), recursive=True))
    for first in firsts:
        target = first[: -len(".part-000")]
        parts = sorted(glob.glob(glob.escape(target) + ".part-[0-9][0-9][0-9]"))
        with open(target, "wb") as out:
            for p in parts:
                with open(p, "rb") as f:
                    shutil.copyfileobj(f, out, 8 << 20)
                os.remove(p)


def select_xcode():
    def version(path):
        return [int(n) for n in re.findall(r"\d+", os.path.basename(path))]
    found = [p for p in glob.glob("/Applications/Xcode_*.app") if re.fullmatch(r".*/Xcode_[0-9.]+\.app", p)]
    if found:
        sh("sudo", "xcode-select", "-s", max(found, key=version), check=True)


def choose_device(wanted, runtime):
    """(device type identifier, runtime identifier) for the first wanted device the chosen runtime supports."""
    data = json.loads(sh("xcrun", "simctl", "list", "-j", "devicetypes", "runtimes", check=True).stdout)

    def version(r):
        return [int(n) for n in r["version"].split(".")]
    runtimes = [r for r in data["runtimes"] if r.get("platform", "iOS") == "iOS" and r.get("isAvailable")]
    if runtime != "latest":
        runtimes = [r for r in runtimes if r["version"] == runtime or r["version"].startswith(runtime + ".")]
    if not runtimes:
        raise RuntimeError(f"no available iOS runtime matches {runtime!r}")
    for name in wanted:
        hits = [(r, t) for r in runtimes for t in r.get("supportedDeviceTypes", []) if t["name"] == name]
        if hits:
            r, t = max(hits, key=lambda c: version(c[0]))
            return name, t["identifier"], r["identifier"], r["version"]
    raise RuntimeError("none of the requested devices exists on this runner: " + ", ".join(wanted))


def boot(udid, status_bar):
    sh("xcrun", "simctl", "boot", udid, check=True)
    sh("xcrun", "simctl", "bootstatus", udid, "-b", timeout=600, check=True)
    # the keyboard's "slide to type" tip would otherwise cover the first text field
    sh("xcrun", "simctl", "spawn", udid, "defaults", "write", "com.apple.Preferences", "DidShowContinuousPathIntroduction", "-bool", "true")
    # ...and slide to type itself, which pops the tip again on some displays
    for domain in ("com.apple.keyboard.preferences", "com.apple.keyboard.ContinuousPath"):
        sh("xcrun", "simctl", "spawn", udid, "defaults", "write", domain, "KeyboardContinuousPathEnabled", "-bool", "false")
    if status_bar:    # a frozen status bar keeps two sets of screenshots comparable
        sh("xcrun", "simctl", "status_bar", udid, "override", "--time", "9:41", "--batteryState", "charged",
           "--batteryLevel", "100", "--wifiBars", "3", "--cellularMode", "notSupported")


def unpack_app(payload, rel, work):
    """Return the path of the .app, copied or extracted into the work directory."""
    src, dest = os.path.join(payload, rel), os.path.join(work, "app")
    os.makedirs(dest)
    if os.path.isdir(src):
        target = os.path.join(dest, os.path.basename(src.rstrip("/")))
        shutil.copytree(src, target, symlinks=True)
    elif src.endswith(".zip"):
        sh("ditto", "-x", "-k", src, dest, timeout=600, check=True)
    else:
        sh("tar", "-xf", src, "-C", dest, timeout=600, check=True)
    apps = sorted(glob.glob(os.path.join(dest, "*.app")) + glob.glob(os.path.join(dest, "*", "*.app")))
    if len(apps) != 1:
        raise RuntimeError(f"app: expected exactly one .app, found {len(apps)}")
    return apps[0]


def resign(app):
    """Ad hoc signature without entitlements: enough for the Simulator, whatever the app was built with."""
    for nested in sorted(glob.glob(os.path.join(app, "*.bundle")) + glob.glob(os.path.join(app, "Frameworks", "*"))):
        sh("codesign", "--force", "--sign", "-", "--timestamp=none", nested, timeout=600, check=True)
    sh("codesign", "--force", "--sign", "-", "--timestamp=none", app, timeout=600, check=True)


def build_hinge(work):
    out = os.path.join(work, "hinge")
    sh("xcrun", "--sdk", "iphonesimulator", "clang", "-arch", "arm64", "-mios-simulator-version-min=15.0", "-fobjc-arc",
       "-framework", "Foundation", "-Wl,-adhoc_codesign", "-o", out, os.path.join(HERE, "hinge.m"), timeout=900, check=True)
    return out


class Run:
    slowest = 5         # how many of the slowest steps the end of a run lists

    def __init__(self, payload, out, only=None):
        self.payload, self.public_out = payload, out
        os.makedirs(out, exist_ok=True)
        join_parts(payload)
        self.m = load(payload)
        if only:      # some sessions of the manifest (a name or a list): the others run elsewhere, or ran already
            names = [only] if isinstance(only, str) else list(only)
            unknown = [n for n in names if n not in [s["name"] for s in self.m["sessions"]]]
            if unknown:
                raise RuntimeError(f"the manifest has no session named {', '.join(map(repr, unknown))}")
            self.m["sessions"] = [s for s in self.m["sessions"] if s["name"] in names]
        self.work = tempfile.mkdtemp(prefix="irw-", dir=self.work_parent())
        # when results are sealed, nothing readable is ever written to the uploaded directory
        self.out = os.path.join(self.work, "out") if self.m["encrypt_to"] else out
        os.makedirs(os.path.join(self.out, "logs"), exist_ok=True)
        self.lock = threading.Lock()
        self.started = time.time()
        self.timings = {}
        self.checks = []      # checks the manifest asked for and that could not be made, said once each

    def work_parent(self):
        """Where the work directory goes (the system's temporary directory by default)."""
        return None

    def log(self, text, public=False):
        """Everything goes to the run log file; the console only gets it unless the run is quiet."""
        with self.lock:
            with open(os.path.join(self.out, "logs", "runner.txt"), "a") as f:
                f.write(text + "\n")
            if public or not self.m["quiet"]:
                print(text, flush=True)

    def timed(self, name, start):
        self.timings[name] = round(time.time() - start, 1)
        self.log(f"{name}: {self.timings[name]} s", public=True)

    def parallel(self, jobs):
        """Run {name: callable} in threads; re-raise the first failure."""
        errors, threads = {}, []

        def wrap(name, fn):
            try:
                fn()
            except Exception:
                errors[name] = traceback.format_exc()
        for name, fn in jobs.items():
            t = threading.Thread(target=wrap, args=(name, fn))
            t.start()
            threads.append(t)
        for t in threads:
            t.join()
        for name, tb in errors.items():
            self.log(f"{name} failed:\n{tb}")
        if errors:
            raise RuntimeError("failed: " + ", ".join(sorted(errors)))

    def prepare(self):
        m, t = self.m, time.time()
        if m["xcode"] == "latest":
            select_xcode()
        self.log(sh("xcodebuild", "-version").stdout.strip().replace("\n", ", ") + ", " + sh("uname", "-m").stdout.strip())
        self.log(", ".join(sh("sysctl", "-n", "machdep.cpu.brand_string", "hw.ncpu", "hw.memsize").stdout.split("\n")[:3]))
        name, dtype, runtime, version = choose_device(m["device"], m["runtime"])
        self.log(f"device: {name}, iOS {version}")
        self.udids = {}
        for s in m["sessions"]:
            self.udids[s["name"]] = sh("xcrun", "simctl", "create", "irw-" + s["name"], dtype, runtime, check=True).stdout.strip()
        jobs = {"boot " + n: (lambda u=u: boot(u, m["status_bar"])) for n, u in self.udids.items()}
        if any(s["hinge"] for s in m["sessions"]):
            jobs["hinge"] = lambda: setattr(self, "hinge", build_hinge(self.work))

        def app():
            self.app = unpack_app(self.payload, m["app"], self.work)
            # signed before the overlays go in: the Simulator checks their seal neither at install nor at launch,
            # and hashing hundreds of megabytes while simulators boot takes minutes
            if m["resign"]:
                resign(self.app)
            for o in m["overlays"]:
                into = os.path.join(self.app, o["into"])
                os.makedirs(into, exist_ok=True)
                cmd = ["tar", "-xf", os.path.join(self.payload, o["archive"]), "-C", into]
                if o["strip"]:
                    cmd += ["--strip-components", str(o["strip"])]
                if o["member"]:
                    cmd.append(o["member"])
                sh(*cmd, timeout=900, check=True)
            with open(os.path.join(self.app, "Info.plist"), "rb") as f:
                info = plistlib.load(f)
            self.bundle_id, self.executable = info["CFBundleIdentifier"], info.get("CFBundleExecutable", "")
        jobs["app"] = app
        self.parallel(jobs)
        self.timed("prepare", t)
        t = time.time()
        self.parallel({"install " + n: (lambda u=u: sh("xcrun", "simctl", "install", u, self.app, timeout=900, check=True))
                       for n, u in self.udids.items()})
        self.timed("install", t)

    def session(self, s):
        m, udid = self.m, self.udids[s["name"]]
        data = sh("xcrun", "simctl", "get_app_container", udid, self.bundle_id, "data", check=True).stdout.strip()
        signal_dir = os.path.join(data, m["signals"]["dir"])
        shutil.rmtree(signal_dir, ignore_errors=True)
        os.makedirs(signal_dir)
        for e in m["seed"]:
            dest = os.path.join(data, e["to"])
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copyfile(os.path.join(self.payload, e["from"]), dest)
        hinge = None
        if s["hinge"]:
            # the helper has to stay alive for as long as the device should hold its posture
            hinge = subprocess.Popen(["xcrun", "simctl", "spawn", udid, self.hinge], stdin=subprocess.PIPE, text=True,
                                     stdout=open(os.path.join(self.out, "logs", f"hinge-{s['name']}.txt"), "w"), stderr=subprocess.STDOUT)
            for command in s["hinge"]:
                hinge.stdin.write(command + "\n")
                hinge.stdin.flush()
            time.sleep(2)
        env = dict(os.environ)
        for k, v in {**m["env"], **s["env"]}.items():
            env["SIMCTL_CHILD_" + k] = v.replace("{session}", s["name"])
        option = ["--mask=black"] + (["--display=" + s["display"]] if s["display"] else [])
        r = sh("xcrun", "simctl", "launch", udid, self.bundle_id, env=env)
        self.log(f"{s['name']}: launch {(r.stdout or r.stderr).strip()}")
        try:
            result = capture.capture_session(
                s["name"], signal_dir, self.out,
                screenshot=lambda path: sh("xcrun", "simctl", "io", udid, "screenshot", *option, path, timeout=90),
                manifest=m, rotate=(lambda path, deg: sh("sips", "-r", str(deg), path)) if s["upright"] else None,
                report=self.log)
        finally:
            sh("xcrun", "simctl", "terminate", udid, self.bundle_id)
            if hinge:
                hinge.stdin.close()
                hinge.terminate()
        self.check_steps(result)
        self.results[s["name"]] = result

    def check_steps(self, result):
        """The checks the manifest asks for on each step, made where the results are collected."""
        self.check_black(result)
        if self.m["max_step_seconds"] is not None:
            capture.flag_slow(result, self.m["max_step_seconds"], report=self.log)

    def check_black(self, result):
        """Manifest `max_black`: the steps whose screenshot is almost entirely black fail."""
        if self.m["max_black"] is None:
            return
        note = capture.flag_black(result, self.out, self.m["max_black"], report=self.log)
        if note and note not in self.checks:
            self.checks.append(note)
            self.log(note, public=True)

    def sessions(self):
        t = time.time()
        self.results = {}
        try:
            self.parallel({s["name"]: (lambda s=s: self.session(s)) for s in self.m["sessions"]})
        finally:
            self.timed("sessions", t)

    def collect_logs(self):
        """The app's logs and crash reports, into logs/."""
        # the whole run, however long it took (and never less than the hour it always was)
        last = f"{max(60, int((time.time() - self.started) / 60) + 5)}m"
        for name, udid in getattr(self, "udids", {}).items():
            for i, predicate in enumerate(self.m["logs"]):
                r = sh("xcrun", "simctl", "spawn", udid, "log", "show", "--last", last, "--style", "compact", "--predicate", predicate, timeout=300)
                with open(os.path.join(self.out, "logs", f"app-{name}-{i}.txt"), "w") as f:
                    f.write(r.stdout or r.stderr)
        executable = getattr(self, "executable", "")
        if executable:
            for crash in glob.glob(os.path.expanduser(f"~/Library/Logs/DiagnosticReports/{glob.escape(executable)}*")):
                shutil.copy(crash, os.path.join(self.out, "logs"))

    def index_extra(self):
        """Keys a backend adds to index.json."""
        return {}

    def collect(self):
        self.collect_logs()
        extra = {**self.index_extra(), **({"not_checked": self.checks} if self.checks else {})}
        index, status = build_index(self.m, getattr(self, "results", {}), self.timings, extra)
        with open(os.path.join(self.out, "index.json"), "w") as f:
            json.dump(index, f, ensure_ascii=False, indent=1)
        summary = ", ".join(f"{n}: {v['captured']}/{v['steps']}" for n, v in index["sessions"].items()) or "no session ran"
        self.log(f"captured {summary}", public=True)
        report.write_table(index, self.out)
        for line in report.slowest_lines(index, self.slowest):
            self.log(line)
        if self.m["quiet"]:     # the public log gets the slowest steps without their names
            for line in report.slowest_lines(index, self.slowest, ids=False):
                print(line, flush=True)
        self.log(f"status: {status}" + "".join(f", {n} {v['status']}" for n, v in index["sessions"].items()
                                                if v["status"] != status), public=True)
        return status

    def shutdown(self):
        sh("xcrun", "simctl", "shutdown", "all")

    def finish(self):
        if self.m["encrypt_to"]:
            crypto.seal(self.out, os.path.join(self.payload, self.m["encrypt_to"]), self.public_out)
            self.log("results sealed", public=True)
        self.shutdown()
        shutil.rmtree(self.work, ignore_errors=True)


def build_index(m, results, timings, extra=None):
    """index.json for a run, and its status (capture.session_status; a session that never ran makes the run
    incomplete). Same layout whatever ran the sessions."""
    steps = [step for s in m["sessions"] for step in results.get(s["name"], {}).get("steps", [])]
    # in the manifest's order, whichever session finished first
    results = {s["name"]: results[s["name"]] for s in m["sessions"] if s["name"] in results}
    statuses = {n: capture.session_status(r, m["info_keys"]["error"]) for n, r in results.items()}
    status = capture.worst(statuses.values())
    if len(results) != len(m["sessions"]):
        status = capture.INCOMPLETE
    index = {
        "run": os.environ.get("GITHUB_RUN_ID"), "status": status, "planned": [s["name"] for s in m["sessions"]],
        "timings": timings,
        "sessions": {n: {"seconds": r["seconds"], "done": r["done"], "steps": len(r["steps"]),
                         "captured": sum(1 for s in r["steps"] if s.get("file")), "status": statuses[n]}
                     for n, r in results.items()},
        "steps": steps,
        **(extra or {}),
    }
    return index, status


CANNOT_START = 2       # exit code when the run could not even start


def run(payload, out, only=None, backend=Run, slowest=None):
    try:
        r = backend(payload, out, only)
    except Exception as e:
        print(f"cannot start: {e}", file=sys.stderr)
        return CANNOT_START
    if slowest is not None:
        r.slowest = slowest
    status = capture.INCOMPLETE
    try:
        r.prepare()
        r.sessions()
    except Exception as e:
        r.log("stopped: " + (traceback.format_exc() if not r.m["quiet"] else type(e).__name__), public=True)
        r.log(traceback.format_exc())
    finally:
        try:
            status = r.collect()
        finally:
            r.finish()
    return capture.EXIT_CODES[status]
