"""The payload manifest: what to run, on which simulated device, and how the app reports its steps.

See docs/payload.md for the format. Everything here is plain data validation, so it runs anywhere.
"""
import json
import os
import re

DEFAULT_SIGNALS = {"dir": "Library/IRW", "ready": "ready-{n:03d}.json", "ack": "ack-{n:03d}", "done": "done.json"}
DEFAULT_INFO_KEYS = {"id": "id", "width": "width", "height": "height", "orientation": "orientation", "error": "error"}
SESSION_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# x86sim keeps the app's os_log in a file and hands out its last lines: enough for a long run's whole log
LOG_LINES = 1_000_000
HINGE_COMMAND = re.compile(r"^(angle \d+(\.\d+)?|sweep \d+(\.\d+)? \d+(\.\d+)? \d+|orientation [1-4])$")


class ManifestError(ValueError):
    pass


def _inside(path):
    """A path that stays inside the directory it is resolved against."""
    return isinstance(path, str) and path and not os.path.isabs(path) and ".." not in path.split("/")


def _env(value, where):
    if not isinstance(value, dict):
        raise ManifestError(f"{where}: env must be an object")
    for k, v in value.items():
        if not ENV_NAME.match(k) or not isinstance(v, str):
            raise ManifestError(f"{where}: env entries must be NAME: \"string\" (got {k!r})")
    return dict(value)


def validate(raw):
    """Return a normalized copy of a manifest, or raise ManifestError naming the first problem."""
    if not isinstance(raw, dict):
        raise ManifestError("the manifest must be a JSON object")
    m = {}

    m["app"] = raw.get("app")
    if not _inside(m["app"]):
        raise ManifestError("app: a relative path to a .app directory, or to a .tar.gz/.zip holding one, is required")

    devices = raw.get("device", ["iPhone 17", "iPhone 16", "iPhone 15"])
    devices = [devices] if isinstance(devices, str) else devices
    if not isinstance(devices, list) or not devices or not all(isinstance(d, str) and d for d in devices):
        raise ManifestError("device: a device type name, or a list of names tried in order")
    m["device"] = devices

    m["runtime"] = raw.get("runtime", "latest")
    if not isinstance(m["runtime"], str) or not re.match(r"^(latest|\d+(\.\d+){0,2})$", m["runtime"]):
        raise ManifestError("runtime: \"latest\" or an iOS version such as \"18.2\"")

    m["xcode"] = raw.get("xcode", "default")
    if m["xcode"] not in ("default", "latest"):
        raise ManifestError("xcode: \"default\" (whatever the runner selects) or \"latest\"")

    m["env"] = _env(raw.get("env", {}), "manifest")

    sessions = raw.get("sessions", [{"name": "main"}])
    if not isinstance(sessions, list) or not sessions:
        raise ManifestError("sessions: a non-empty list")
    m["sessions"], seen = [], set()
    for s in sessions:
        if not isinstance(s, dict) or not isinstance(s.get("name"), str) or not SESSION_NAME.match(s["name"]):
            raise ManifestError("sessions: each one needs a name made of letters, digits, dots, dashes or underscores")
        if s["name"] in seen:
            raise ManifestError(f"sessions: {s['name']!r} appears twice")
        seen.add(s["name"])
        hinge = s.get("hinge", [])
        if not isinstance(hinge, list) or not all(isinstance(c, str) and HINGE_COMMAND.match(c) for c in hinge):
            raise ManifestError(f"session {s['name']}: hinge is a list of \"angle A\", \"sweep A B MS\" or \"orientation N\"")
        display = s.get("display")
        if display is not None and (not isinstance(display, str) or not re.match(r"^[A-Za-z0-9-]+$", display)):
            raise ManifestError(f"session {s['name']}: display is a simctl display name such as \"primary-1\"")
        m["sessions"].append({
            "name": s["name"], "display": display, "hinge": hinge,
            "upright": bool(s.get("upright", False)),
            "env": _env(s.get("env", {}), f"session {s['name']}"),
        })

    seed = raw.get("seed", [])
    if not isinstance(seed, list):
        raise ManifestError("seed: a list of {from, to}")
    m["seed"] = []
    for e in seed:
        if not isinstance(e, dict) or not _inside(e.get("from")) or not _inside(e.get("to")):
            raise ManifestError("seed: each entry copies a payload file (from) to a path in the app's data container (to)")
        m["seed"].append({"from": e["from"], "to": e["to"]})

    overlays = raw.get("overlays", [])
    if not isinstance(overlays, list):
        raise ManifestError("overlays: a list of {archive, into, member, strip}")
    m["overlays"] = []
    for o in overlays:
        if not isinstance(o, dict) or not _inside(o.get("archive")) or not _inside(o.get("into", ".") or "."):
            raise ManifestError("overlays: each entry unpacks a payload tar (archive) into a path of the app bundle (into)")
        member = o.get("member")
        if member is not None and not _inside(member):
            raise ManifestError("overlays: member must be a relative path inside the archive")
        strip = o.get("strip", 0)
        if not isinstance(strip, int) or strip < 0:
            raise ManifestError("overlays: strip is a number of leading path components to drop")
        m["overlays"].append({"archive": o["archive"], "into": o.get("into", "."), "member": member, "strip": strip})

    layers = raw.get("layers", [])
    if not isinstance(layers, list) or not all(isinstance(r, str) and re.match(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$", r) for r in layers):
        raise ManifestError("layers: a list of branch names in the payload repository")
    m["layers"] = layers

    signals = dict(DEFAULT_SIGNALS)
    signals.update(raw.get("signals", {}) or {})
    if set(signals) != set(DEFAULT_SIGNALS) or not _inside(signals["dir"]):
        raise ManifestError("signals: only dir, ready, ack and done can be set")
    for k in ("ready", "ack"):
        try:
            a, b = signals[k].format(n=1), signals[k].format(n=2)
        except (KeyError, IndexError, ValueError) as e:
            raise ManifestError(f"signals.{k}: not a valid pattern ({e})")
        if a == b or "/" in a:
            raise ManifestError(f"signals.{k}: must be a file name containing {{n}}")
    if "/" in signals["done"] or not signals["done"]:
        raise ManifestError("signals.done: a file name")
    m["signals"] = signals

    keys = dict(DEFAULT_INFO_KEYS)
    keys.update(raw.get("info_keys", {}) or {})
    if set(keys) != set(DEFAULT_INFO_KEYS) or not all(isinstance(v, str) and v for v in keys.values()):
        raise ManifestError("info_keys: only id, width, height, orientation and error can be renamed")
    m["info_keys"] = keys

    for name, default, low, high in (("step_timeout", 90, 1, 600), ("max_missing", 3, 1, 50), ("max_steps", 500, 1, 5000)):
        v = raw.get(name, default)
        if not isinstance(v, int) or isinstance(v, bool) or not low <= v <= high:
            raise ManifestError(f"{name}: a whole number between {low} and {high}")
        m[name] = v

    m["resign"] = bool(raw.get("resign", False))
    m["status_bar"] = bool(raw.get("status_bar", True))
    m["quiet"] = bool(raw.get("quiet", False))

    max_black = raw.get("max_black")
    if max_black is not None and (isinstance(max_black, bool) or not isinstance(max_black, (int, float))
                                  or not 0 < max_black < 1):
        raise ManifestError("max_black: the share of near-black pixels over which a screenshot fails its step, "
                            "between 0 and 1, such as 0.8")
    m["max_black"] = max_black

    max_step = raw.get("max_step_seconds")
    if max_step is not None and (isinstance(max_step, bool) or not isinstance(max_step, (int, float))
                                 or not 0 < max_step <= 3600):
        raise ManifestError("max_step_seconds: the time a step may take, measured by the runner, over which it fails "
                            "(seconds, up to 3600)")
    m["max_step_seconds"] = max_step

    logs = raw.get("logs")
    if logs is not None and (not isinstance(logs, list) or not all(isinstance(p, str) and p for p in logs)):
        raise ManifestError("logs: a list of `log show` predicates")
    m["logs"] = logs or []

    # what only the local x86sim backend reads (docs/local-linux.md); the Mac ignores it
    local = raw.get("x86sim")
    local = {} if local is None else local
    if not isinstance(local, dict) or set(local) - {"skip_env", "log_lines"}:
        raise ManifestError("x86sim: an object with skip_env and log_lines only")
    skip = local.get("skip_env", [])
    if not isinstance(skip, list) or not all(isinstance(k, str) and ENV_NAME.match(k) for k in skip):
        raise ManifestError("x86sim.skip_env: a list of environment variable names")
    lines = local.get("log_lines", LOG_LINES)
    if not isinstance(lines, int) or isinstance(lines, bool) or not 1000 <= lines <= 100_000_000:
        raise ManifestError("x86sim.log_lines: how many of the app's last log lines to keep, between 1000 and 100000000")
    m["x86sim"] = {"skip_env": list(skip), "log_lines": lines}

    m["encrypt_to"] = raw.get("encrypt_to")
    if m["encrypt_to"] is not None and not _inside(m["encrypt_to"]):
        raise ManifestError("encrypt_to: a relative path to an RSA public key (PEM) in the payload")
    if m["quiet"] and not m["encrypt_to"]:
        raise ManifestError("quiet only makes sense together with encrypt_to")
    return m


def load(payload_dir, layers_fetched=True):
    """Read and check a payload. Before its layers are fetched (on the caller's machine), a file that is not
    there may still come from one of them: only the runner can tell."""
    path = os.path.join(payload_dir, "manifest.json")
    try:
        with open(path) as f:
            raw = json.load(f)
    except FileNotFoundError:
        raise ManifestError("the payload has no manifest.json")
    except json.JSONDecodeError as e:
        raise ManifestError(f"manifest.json is not valid JSON: {e}")
    m = validate(raw)
    for label, rel in [("app", m["app"])] + [("seed", e["from"]) for e in m["seed"]] \
            + [("overlays", o["archive"]) for o in m["overlays"]] + ([("encrypt_to", m["encrypt_to"])] if m["encrypt_to"] else []):
        if not os.path.exists(os.path.join(payload_dir, rel)):
            if m["layers"] and not layers_fetched and label != "encrypt_to":
                continue
            raise ManifestError(f"{label}: {rel} is not in the payload")
    return m
