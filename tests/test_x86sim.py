"""The x86sim backend, everything that can be checked without x86sim: configuration, the sandbox command, how the
manifest maps onto local devices, locks, the app key that decides a reinstall, and what comes back."""
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import unittest.mock
import zipfile

from irw import x86sim, x86sim_agent
from irw.capture import capture_session

from .test_capture import FakeApp, write_png
from irw.manifest import ManifestError, validate
from irw.runner import build_index

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def manifest(**raw):
    return validate({"app": "A.app", **raw})


class Config(unittest.TestCase):
    def test_defaults_overrides_and_expansion(self):
        cfg = x86sim.parse_config('# a comment\nSIM_USER=sim\nMODEL="iPhone Duo"\nDEVICES=\'a b\'\nLOCK_a=/x/a.lock\n')
        self.assertEqual(cfg["SIM_HOME"], "/home/sim")
        self.assertEqual(cfg["X86SIM"], "/home/sim/bin/x86sim")
        self.assertEqual(cfg["MODEL"], "iPhone Duo")
        self.assertEqual(x86sim.devices_of(cfg), ["a", "b"])
        self.assertEqual(x86sim.device_lock(cfg, "a"), ("/x/a.lock", "/x/a.lock.who"))
        self.assertEqual(x86sim.device_lock(cfg, "b"), ("/var/lib/irw-x86sim/locks/b.lock", "/var/lib/irw-x86sim/locks/b.lock.who"))
        self.assertEqual(x86sim.device_unit(cfg, "b"), "irw-x86sim-b")

    def test_the_shell_side_has_the_same_defaults(self):
        with open(os.path.join(ROOT, "host", "x86sim", "lib.sh")) as f:
            text = f.read().split("if [ -r")[0]
        shell = x86sim.parse_config(text, defaults={})
        for key, value in x86sim.parse_config("").items():
            self.assertEqual(shell.get(key), value, key)

    def test_the_example_configuration_is_valid_and_matches_the_defaults(self):
        with open(os.path.join(ROOT, "host", "x86sim", "x86sim.conf.example")) as f:
            cfg = x86sim.parse_config(f.read())
        self.assertEqual(cfg, x86sim.parse_config("SIM_HOME=/home/irwsim\n" + "".join(
            f"{k}={v}\n" for k, v in cfg.items() if k not in x86sim.DEFAULTS)))

    def test_a_missing_configuration_says_how_to_set_up(self):
        with self.assertRaises(x86sim.SetupError) as e:
            x86sim.load_config("/nonexistent/x86sim.conf")
        self.assertIn("install.sh", str(e.exception))


class Sandbox(unittest.TestCase):
    cfg = x86sim.parse_config("SIM_USER=sim\nSLICE=test.slice\nUNIT_MEMORY_MAX=6G\n")

    def test_people_homes_are_hidden(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("root:x:0:0::/root:/bin/bash\nalice:x:1000:1000::/home/alice:/bin/zsh\nsim:x:1999:1999::/home/sim:/usr/sbin/nologin\n"
                    "nobody:x:65534:65534::/nonexistent:/usr/sbin/nologin\ndaemon:x:1:1::/usr/sbin:/usr/sbin/nologin\n"
                    "bob:x:1001:1001::/srv/bob:/bin/sh\n")
        try:
            self.assertEqual(x86sim.human_homes("sim", f.name), ["/home/alice", "/srv/bob"])
        finally:
            os.remove(f.name)

    def test_x86sim_never_runs_as_the_caller_or_root(self):
        cmd = x86sim.sandbox(self.cfg, ["/home/sim/bin/x86sim", "check"], hide=["/home/alice"])
        self.assertEqual(cmd[:3], ["sudo", "-n", "systemd-run"])
        self.assertIn("--uid=sim", cmd)
        self.assertIn("--gid=sim", cmd)
        self.assertIn("--slice=test.slice", cmd)
        self.assertIn("MemoryMax=6G", cmd)
        self.assertIn("MemorySwapMax=0", cmd)
        self.assertIn("InaccessiblePaths=-/home/alice", cmd)
        self.assertIn("Environment=HOME=/home/sim", cmd)
        self.assertEqual(cmd[-2:], ["/home/sim/bin/x86sim", "check"])
        self.assertIn("--pipe", cmd)
        # whatever runs as root is systemd-run itself, before the command
        self.assertLess(cmd.index("--uid=sim"), cmd.index("/home/sim/bin/x86sim"))

    def test_a_device_unit_stays_up(self):
        cmd = x86sim.sandbox(self.cfg, ["x86sim", "start", "phone"], unit="irw-x86sim-phone", wait=False, keep_alive=True)
        self.assertNotIn("--wait", cmd)
        self.assertIn("--unit=irw-x86sim-phone", cmd)
        self.assertIn("exec sleep infinity", cmd[cmd.index("/bin/sh") + 2])
        self.assertEqual(cmd[-3:], ["x86sim", "start", "phone"])


class Mapping(unittest.TestCase):
    def foldable(self):
        return manifest(device="iPhone Duo", env={"SCENARIO": "{session}", "FORCE_LANDSCAPE": "0"},
                        sessions=[{"name": "folded"},
                                  {"name": "open", "display": "primary-1", "hinge": ["sweep 0 180 800", "orientation 4"],
                                   "env": {"FORCE_LANDSCAPE": "1"}}],
                        x86sim={"skip_env": ["FORCE_LANDSCAPE"]}, xcode="latest", resign=True, logs=["process == \"A\""])

    def test_poses(self):
        folded, open_ = self.foldable()["sessions"]
        self.assertEqual(x86sim.wanted_angle(folded), 0)
        self.assertEqual(x86sim.wanted_angle(open_), 180)
        self.assertEqual(x86sim.hinge_commands(open_, 0), [["raw", "hinge 180 800"]])
        self.assertEqual(x86sim.hinge_commands(open_, 90), [["raw", "hinge 0 0"], ["raw", "hinge 180 800"]])
        self.assertEqual(x86sim.hinge_commands(folded, 180), [["raw", "hinge 0 800"]])
        self.assertEqual(x86sim.hinge_commands(folded, 0), [])
        self.assertEqual(x86sim.orientation_commands(open_), [["orientation", "4"]])
        half = validate({"app": "A.app", "sessions": [{"name": "h", "hinge": ["angle 130"]}]})["sessions"][0]
        self.assertEqual(x86sim.wanted_angle(half), 130)
        self.assertEqual(x86sim.hinge_commands(half, 0), [["raw", "hinge 130"]])

    def test_skipped_environment_is_reported_not_dropped(self):
        m = self.foldable()
        env, skipped = x86sim.session_env(m, m["sessions"][1])
        self.assertEqual(env, {"SCENARIO": "open"})
        self.assertEqual(skipped, ["FORCE_LANDSCAPE"])
        notes = x86sim.not_honoured(m)
        self.assertTrue(any("FORCE_LANDSCAPE" in n and "session open" in n for n in notes))
        self.assertTrue(any("FORCE_LANDSCAPE" in n and "session folded" in n for n in notes))
        for word in ("xcode", "resign", "logs", "display"):
            self.assertTrue(any(n.startswith(word) or f": {word} " in n for n in notes), word)
        self.assertEqual(x86sim.not_honoured(manifest()), [])

    def test_the_manifest_block(self):
        self.assertEqual(manifest()["x86sim"], {"skip_env": [], "log_lines": 1_000_000})
        self.assertEqual(manifest(x86sim={"log_lines": 5000})["x86sim"]["log_lines"], 5000)
        for bad in ({"skip_env": "A"}, {"skip_env": ["no spaces"]}, {"other": 1}, [], {"log_lines": 10}, {"log_lines": True},
                    {"log_lines": "all"}):
            with self.assertRaises(ManifestError):
                manifest(x86sim=bad)

    def test_devices_by_model_and_runtime(self):
        states = {"a": {"exists": True, "model": "iPhone 17", "runtime": "ios-27.2-24B8117-arm64", "angle": None},
                  "b": {"exists": True, "model": "iPhone Duo", "runtime": "ios-27.2-24B91016s-arm64", "angle": 0.0},
                  "c": {"exists": True, "model": "iPhone Duo", "runtime": "ios-27.2-24B91016s-arm64", "angle": 180.0}}
        self.assertEqual(x86sim.matching_devices(manifest(device=["iPhone 18", "iPhone Duo"]), states, ["a", "b", "c"]),
                         ("iPhone Duo", ["b", "c"]))
        self.assertEqual(x86sim.matching_devices(manifest(device="iPhone Duo", runtime="27"), states, ["a", "b", "c"])[1], ["b", "c"])
        with self.assertRaises(x86sim.SetupError):
            x86sim.matching_devices(manifest(device="iPhone Duo", runtime="26.1"), states, ["a", "b", "c"])
        with self.assertRaises(x86sim.SetupError) as e:
            x86sim.matching_devices(manifest(device="iPad Pro"), states, ["a", "b", "c"])
        self.assertIn("iPhone Duo", str(e.exception))

    def test_a_device_already_in_the_pose_is_preferred(self):
        m = self.foldable()
        states = {"b": {"exists": True, "angle": 180.0}, "c": {"exists": True, "angle": 0.0}}
        self.assertEqual(x86sim.assign(m["sessions"], states, ["b", "c"]), {"folded": "c", "open": "b"})
        self.assertEqual(x86sim.assign(m["sessions"][1:], states, ["b", "c"]), {"open": "b"})
        with self.assertRaises(x86sim.SetupError):
            x86sim.assign(m["sessions"], {"b": states["b"]}, ["b"])


class AppKey(unittest.TestCase):
    def payload(self, d):
        os.makedirs(os.path.join(d, "A.app"))
        with open(os.path.join(d, "A.app", "A"), "w") as f:
            f.write("binary")
        os.chmod(os.path.join(d, "A.app", "A"), 0o755)
        with tarfile.open(os.path.join(d, "media.tar"), "w") as t:
            info = tarfile.TarInfo("media/a.png")
            info.size = 3
            t.addfile(info, io.BytesIO(b"png"))

    def test_the_key_follows_what_ends_up_installed(self):
        with tempfile.TemporaryDirectory() as d:
            self.payload(d)
            m = manifest(overlays=[{"archive": "media.tar", "into": "Res"}])
            key = x86sim.app_key(d, m)
            self.assertEqual(key, x86sim.app_key(d, m))          # unchanged: no reinstall
            self.assertNotEqual(key, x86sim.app_key(d, manifest(overlays=[{"archive": "media.tar", "into": "Other"}])))
            os.chmod(os.path.join(d, "A.app", "A"), 0o644)
            self.assertNotEqual(key, x86sim.app_key(d, m))       # a mode is part of the bundle
            os.chmod(os.path.join(d, "A.app", "A"), 0o755)
            with open(os.path.join(d, "A.app", "A"), "a") as f:
                f.write("!")
            self.assertNotEqual(key, x86sim.app_key(d, m))

    def test_a_zipped_app_keeps_its_executable(self):
        with tempfile.TemporaryDirectory() as d:
            info = zipfile.ZipInfo("A.app/A")
            info.external_attr = 0o100755 << 16
            with zipfile.ZipFile(os.path.join(d, "a.zip"), "w") as z:
                z.writestr(info, "binary")
                z.writestr("A.app/Info.plist", "x")
            app = x86sim.unpack_app(d, "a.zip", os.path.join(d, "work"))
            self.assertTrue(app.endswith("A.app"))
            self.assertTrue(os.access(os.path.join(app, "A"), os.X_OK))


class FakeX86sim:
    """Stands in for x86sim in the agent: an app installed somewhere, moved by each install."""

    def __init__(self, root):
        self.root, self.installs = root, 0
        self.install_to(1)

    def install_to(self, n):
        self.where = os.path.join(self.root, f"container-{n}", "A.app")
        os.makedirs(self.where, exist_ok=True)
        with open(os.path.join(self.where, "Info.plist"), "w") as f:
            f.write(str(n))

    def __call__(self, *args, timeout=0, check=False, out=None):
        args = [a for a in args if a not in ("--phone", "phone")]
        if args[0] == "get_app_container":
            return 0, self.where + "\n"
        if args[0] == "install":
            self.installs += 1
            self.install_to(self.installs + 1)
            return 0, "installed"
        if args[0] == "listapps":
            return 0, "com.example.a"
        return 0, ""


class InstallSkip(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.saved = x86sim_agent.STATE, x86sim_agent.x
        x86sim_agent.STATE = os.path.join(self.d.name, "state")
        for key in ("k1", "k2"):
            os.makedirs(os.path.join(x86sim_agent.STATE, "apps", key, "A.app"))
            with open(os.path.join(x86sim_agent.STATE, "apps", key, "meta.json"), "w") as f:
                json.dump({"app": "A.app", "bundle_id": "com.example.a", "stale_markers": [self.d.name + "/other-{device}"]}, f)
        self.fake = x86sim_agent.x = FakeX86sim(os.path.join(self.d.name, "device"))

    def tearDown(self):
        x86sim_agent.STATE, x86sim_agent.x = self.saved
        self.d.cleanup()

    def test_same_app_is_not_installed_twice(self):
        open(os.path.join(self.d.name, "other-phone"), "w").close()
        self.assertTrue(x86sim_agent.cmd_install("phone", "k1")["installed"])
        self.assertFalse(os.path.exists(os.path.join(self.d.name, "other-phone")))     # the other tool will reinstall
        self.assertFalse(x86sim_agent.cmd_install("phone", "k1")["installed"])
        self.assertTrue(x86sim_agent.cmd_install("phone", "k2")["installed"])
        self.assertEqual(self.fake.installs, 2)

    def test_an_install_by_another_tool_is_noticed(self):
        x86sim_agent.cmd_install("phone", "k1")
        self.fake.install_to(99)          # someone else installed their build
        self.assertTrue(x86sim_agent.cmd_install("phone", "k1")["installed"])


class Transfer(unittest.TestCase):
    def tar(self, entries):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            for name, kind, data in entries:
                info = tarfile.TarInfo(name)
                if kind == "link":
                    info.type, info.linkname = tarfile.SYMTYPE, data
                    t.addfile(info)
                else:
                    info.size = len(data)
                    t.addfile(info, io.BytesIO(data))
        buf.seek(0)
        return buf

    def test_results_come_back_as_plain_files_only(self):
        with tempfile.TemporaryDirectory() as d:
            names = x86sim.safe_extract(self.tar([("main/000-a.png", "file", b"png"), ("logs/app-main.txt", "file", b"log")]), d)
            self.assertEqual(sorted(names), ["logs/app-main.txt", "main/000-a.png"])
            for bad in ([("main/x.png", "link", "/etc/shadow")], [("../escape", "file", b"x")], [("/abs", "file", b"x")]):
                with self.assertRaises(RuntimeError):
                    x86sim.safe_extract(self.tar(bad), d)
            self.assertFalse(os.path.exists(os.path.join(os.path.dirname(d), "escape")))

    def test_the_sandbox_refuses_links_too(self):
        saved_state, saved_stdin = x86sim_agent.STATE, sys.stdin
        with tempfile.TemporaryDirectory() as d:
            x86sim_agent.STATE = d

            class Stdin:
                buffer = None
            try:
                Stdin.buffer = self.tar([("call.json", "file", b"{}"), ("seed/0", "file", b"save")])
                sys.stdin = Stdin
                x86sim_agent.cmd_receive_call("c1")
                with open(os.path.join(d, "calls", "c1", "seed", "0")) as f:
                    self.assertEqual(f.read(), "save")
                Stdin.buffer = self.tar([("seed/0", "link", "/home")])
                with self.assertRaises(RuntimeError):
                    x86sim_agent.cmd_receive_call("c2")
            finally:
                x86sim_agent.STATE, sys.stdin = saved_state, saved_stdin


class Locks(unittest.TestCase):
    def test_one_holder_and_a_message_naming_it(self):
        with tempfile.TemporaryDirectory() as d:
            path, who = os.path.join(d, "locks", "phone.lock"), os.path.join(d, "locks", "phone.who")
            first, second = x86sim.DeviceLock(path, who), x86sim.DeviceLock(path, who)
            self.assertTrue(first.acquire("phone", "pid 1, first run", print))
            self.assertFalse(second.acquire("phone", "pid 2", print, blocking=False))
            self.assertIsNone(second.f)
            said = []
            got = threading.Event()

            def wait():
                second.acquire("phone", "pid 2, second run", said.append)
                got.set()
            threading.Thread(target=wait, daemon=True).start()
            time.sleep(0.3)
            self.assertFalse(got.is_set())
            self.assertIn("held by pid 1, first run", said[0])
            first.release()
            self.assertTrue(got.wait(5))
            self.assertIn("free after", said[1])
            with open(who) as f:
                self.assertEqual(f.read().strip(), "pid 2, second run")
            second.release()

    def test_a_lock_is_released_when_its_holder_dies(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "phone.lock")
            # a call that takes the lock and dies without releasing it
            code = "import sys; from irw.x86sim import DeviceLock; DeviceLock(sys.argv[1], sys.argv[1] + '.who').acquire('phone', 'x', print); import os; os._exit(0)"
            subprocess.run([sys.executable, "-c", code, path], cwd=ROOT, check=True, capture_output=True)
            lock = x86sim.DeviceLock(path, path + ".who")
            self.assertTrue(lock.acquire("phone", "", print, blocking=False))
            lock.release()


class Results(unittest.TestCase):
    def test_same_index_layout_as_the_mac(self):
        m = manifest(sessions=[{"name": "folded"}, {"name": "open"}])
        results = {"folded": {"seconds": 3.0, "done": {"steps": 1}, "steps": [{"n": 0, "session": "folded", "file": "folded/000-a.png"}]},
                   "open": {"seconds": 4.0, "done": {"steps": 1}, "steps": [{"n": 0, "session": "open", "file": "open/000-a.png"}]}}
        index, status = build_index(m, results, {"prepare": 1.0}, {"backend": "x86sim"})
        self.assertEqual(status, "passed")
        self.assertEqual(set(index), {"run", "status", "planned", "timings", "sessions", "steps", "backend"})
        self.assertEqual([s["file"] for s in index["steps"]], ["folded/000-a.png", "open/000-a.png"])
        self.assertEqual(index["sessions"]["open"], {"seconds": 4.0, "done": {"steps": 1}, "steps": 1, "captured": 1,
                                                     "status": "passed"})
        _, status = build_index(m, {"folded": results["folded"]}, {})
        self.assertEqual(status, "incomplete")        # a session that never ran

    def test_an_app_that_dies_ends_its_session_at_once(self):
        m = manifest(step_timeout=60)
        with tempfile.TemporaryDirectory() as d:
            t = time.time()
            result = capture_session("main", d, os.path.join(d, "out"), lambda p: None, m, report=lambda _: None,
                                     alive=lambda: "the app is not running (last exit: SIGABRT)", alive_every=0.1)
            self.assertLess(time.time() - t, 5)
            self.assertEqual(result["done"], {"error": "the app is not running (last exit: SIGABRT)"})


class FakeDevice:
    """Stands in for x86sim in the agent's session command: an app that plays its steps in its data container."""

    def __init__(self, root, steps, log_lines=10):
        self.data, self.steps, self.log_lines, self.calls = os.path.join(root, "data"), steps, log_lines, []
        os.makedirs(self.data)

    def __call__(self, *args, timeout=0, check=False, out=None):
        self.calls.append(args)
        args = args[2:] if args[:1] == ("--phone",) else args
        if args[0] == "get_app_container":
            return 0, self.data + "\n"
        if args[0] == "launch":
            m = validate({"app": "A.app"})
            FakeApp(os.path.join(self.data, m["signals"]["dir"]), self.steps, m["signals"]).start()
            return 0, "launched"
        if args[0] == "screenshot":
            write_png(args[1])
        if args[0] == "logs":
            out.write("".join(f"{i} line\n" for i in range(self.log_lines)))
        return 0, ""


class AgentSession(unittest.TestCase):
    def test_a_session_in_the_sandbox_keeps_as_many_log_lines_as_asked(self):
        saved = x86sim_agent.STATE, x86sim_agent.x
        with tempfile.TemporaryDirectory() as d:
            try:
                x86sim_agent.STATE = os.path.join(d, "state")
                call = os.path.join(x86sim_agent.STATE, "calls", "c1")
                os.makedirs(call)
                with open(os.path.join(call, "call.json"), "w") as f:
                    json.dump({"device": "phone", "bundle_id": "com.example.a", "session": "main", "env": {"A": "1"},
                               "manifest": manifest(step_timeout=2, x86sim={"log_lines": 250000})}, f)
                fake = x86sim_agent.x = FakeDevice(d, [{"id": "home"}, {"id": "list"}])
                with unittest.mock.patch("builtins.print"):
                    answer = x86sim_agent.cmd_session("c1")
                self.assertEqual(answer, {"captured": 2, "steps": 2})
                logs = [c for c in fake.calls if "logs" in c][0]
                self.assertEqual(logs[logs.index("--lines") + 1], "250000")
                self.assertIn("A=1", [c for c in fake.calls if "launch" in c][0])
                with open(os.path.join(call, "out", "result.json")) as f:
                    steps = json.load(f)["steps"]
                self.assertEqual([s["file"] for s in steps], ["main/000-home.png", "main/001-list.png"])
                self.assertTrue(all(isinstance(s["at"], float) for s in steps))
            finally:
                x86sim_agent.STATE, x86sim_agent.x = saved


class BootingDevice:
    """Stands in for x86sim during a boot: each `wait home S` takes S seconds of a clock of its own and says what the
    device shows then, `no frame`, the measure of a frame, or the home screen (exit 0)."""

    def __init__(self, first_frame_at=None, home_at=None):
        self.first_frame_at, self.home_at, self.now, self.calls = first_frame_at, home_at, 0.0, []

    def __call__(self, *args, timeout=0, check=False, out=None):
        self.calls.append(args)
        args = args[2:] if args[:1] == ("--phone",) else args
        if args[:2] != ("wait", "home"):
            return 0, ""
        end = self.now + float(args[2])
        if self.home_at is not None and self.home_at <= end:
            self.now = max(self.now, self.home_at)
            return 0, json.dumps({"bright": 0.2, "dark": 0.0, "sat": 30.0, "seq": 400}) + "\n"
        self.now = end
        if self.first_frame_at is not None and self.first_frame_at <= end:
            return 1, json.dumps({"bright": 0.0, "dark": 1.0, "sat": 0.0, "seq": 27}) + "\n"
        return 1, "no frame\n"

    def boot(self, *args):
        saved = x86sim_agent.x
        x86sim_agent.x = self
        try:
            with unittest.mock.patch.object(x86sim_agent.time, "time", lambda: self.now), \
                 unittest.mock.patch.object(x86sim_agent.time, "sleep", lambda s: setattr(self, "now", self.now + s)):
                return x86sim_agent.cmd_boot_finish("phone", "0", *args)
        finally:
            x86sim_agent.x = saved

    def waits(self):
        return [c for c in self.calls if "wait" in c]


class Boot(unittest.TestCase):
    def test_a_device_that_boots_is_waited_for_by_slices(self):
        device = BootingDevice(first_frame_at=8, home_at=37)
        self.assertEqual(device.boot(), {"home": True, "home_seconds": 37.0})
        self.assertEqual([c[-1] for c in device.waits()], ["15", "15", "15"])
        self.assertTrue(any("defaults" in c for c in device.calls))        # the settings come after the home screen

    def test_a_device_that_draws_nothing_is_given_up_early(self):
        device = BootingDevice()
        answer = device.boot()
        self.assertEqual(answer, {"home": False, "seconds": 120.0, "said": "no frame"})
        self.assertFalse(any("defaults" in c for c in device.calls))

    def test_a_slow_device_that_draws_keeps_its_whole_wait(self):
        # its first frame comes before the limit, its home screen long after: late, not stuck
        device = BootingDevice(first_frame_at=100, home_at=400)
        self.assertEqual(device.boot(), {"home": True, "home_seconds": 400.0})
        device = BootingDevice(first_frame_at=100)
        with self.assertRaisesRegex(RuntimeError, r"did not reach the home screen in 900 s: \{.*\"seq\": 27\}"):
            device.boot()

    def test_the_limits_are_arguments(self):
        device = BootingDevice()
        self.assertEqual(device.boot("900", "30", "10")["seconds"], 30.0)
        self.assertEqual(len(device.waits()), 3)

    def test_what_the_wait_says_about_frames(self):
        self.assertEqual(x86sim_agent.frame_of('{"bright":0.157,"dark":0.019,"sat":29.817,"seq":3433}\n'), 3433)
        for text in ("no frame\n", "", "x86sim: no device phone\n", "{broken\n", "no answer in 75 s"):
            self.assertIsNone(x86sim_agent.frame_of(text), text)

    def run_with(self, answers):
        """An X86simRun whose device answers boot-finish with `answers`, in order."""
        r = object.__new__(x86sim.X86simRun)
        r.cfg, r.m, r.hide, r.said, r.started = dict(x86sim.DEFAULTS), manifest(), [], [], []
        r.log = lambda text, public=False: r.said.append((text, public))
        r.available_wait = lambda: True
        r.x86sim = lambda *args, timeout=0: (0, "")
        r.free_unit = lambda d: f"unit-{d}"
        r.agent = lambda command, *args: (r.started.append(args), answers.pop(0))[1]
        return r

    def boot(self, r):
        done = subprocess.CompletedProcess([], 0, "", "")
        with unittest.mock.patch.object(x86sim, "sandbox", return_value=["true"]), \
             unittest.mock.patch.object(x86sim.subprocess, "run", return_value=done):
            return r.boot("phone")

    def test_a_device_without_a_frame_is_restarted_once(self):
        stuck = {"ok": True, "home": False, "seconds": 120.0, "said": "no frame"}
        home = {"ok": True, "home": True, "home_seconds": 31.0}
        r = self.run_with([dict(home)])
        self.assertEqual(self.boot(r), {**home, "restarted": False})
        self.assertEqual((r.said, r.started), ([], [("phone", "1", "900", "120")]))
        r = self.run_with([dict(stuck), dict(home)])
        self.assertEqual(self.boot(r), {**home, "restarted": True})
        self.assertEqual(r.said, [("phone: no frame 120 s after its start (no frame), restarting it once", True)])
        self.assertEqual(len(r.started), 2)
        r = self.run_with([dict(stuck), dict(stuck), dict(home)])
        with self.assertRaisesRegex(RuntimeError, "phone: no frame after a restart either, 120 s after its second start"):
            self.boot(r)
        self.assertEqual(len(r.started), 2)        # never a third start


class CutLog(unittest.TestCase):
    def run_of(self, out, lines):
        r = object.__new__(x86sim.X86simRun)
        r.out, r.m, r.logs, r.said = out, manifest(x86sim={"log_lines": 1000}), {}, []
        r.log = lambda text, public=False: r.said.append(text)
        os.makedirs(os.path.join(out, "logs"), exist_ok=True)
        with open(os.path.join(out, "logs", "app-main.txt"), "w") as f:
            f.write("x\n" * lines)
        r.check_log("main")
        return r

    def test_a_log_over_the_limit_is_said_to_be_cut(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.run_of(d, 999)
            self.assertEqual((r.logs["main"], r.said), ({"file": "logs/app-main.txt", "lines": 999}, []))
            r = self.run_of(d, 1026)
            self.assertTrue(r.logs["main"]["cut"])
            self.assertIn("x86sim.log_lines", r.said[0])


class Docs(unittest.TestCase):
    def test_public_files_name_no_private_path(self):
        for base in ("irw", "host", "docs", "tests"):
            for dirpath, _, files in os.walk(os.path.join(ROOT, base)):
                for name in files:
                    if name.endswith((".pyc",)):
                        continue
                    with open(os.path.join(dirpath, name), errors="replace") as f:
                        text = f.read()
                    self.assertIsNone(re.search(r"/home/(?!irwsim|sim\b|alice|bob|you\b)[a-z]", text), name)


if __name__ == "__main__":
    unittest.main()
