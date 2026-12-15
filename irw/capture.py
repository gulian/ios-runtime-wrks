"""The capture loop: wait for the app to say a step is on screen, take the screenshot, tell the app to go on.

The app drives itself. For step N it writes a small JSON file (`ready-NNN.json` by default) into its own data
container once the screen has settled, then waits for the acknowledgement file (`ack-NNN`) before moving on.
When it has nothing left it writes `done.json`. See docs/protocol.md.

The loop knows nothing about simctl: it gets a `screenshot(path) -> bool` callable, which keeps it testable
without a Mac.
"""
import json
import os
import re
import struct
import time

SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def png_size(path):
    """(width, height) of a PNG file, or (0, 0) if it is not a complete PNG header."""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
    except OSError:
        return (0, 0)
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return (0, 0)
    return struct.unpack(">II", head[16:24])


def needs_rotation(info, keys, size):
    """Degrees to rotate a screenshot so it follows a landscape interface, or 0.

    Some displays are captured in their native portrait orientation even when the interface is in landscape.
    The app reports its window size (and optionally UIInterfaceOrientation: 3 landscape right, 4 landscape left).
    """
    try:
        w, h = float(info.get(keys["width"], 0)), float(info.get(keys["height"], 0))
    except (TypeError, ValueError):
        return 0
    if not (w > h > 0 and 0 < size[0] < size[1]):
        return 0
    return {3: 90, 4: 270}.get(info.get(keys["orientation"]), 90)


def _read_json(path):
    try:
        with open(path) as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {"value": v}
    except (OSError, json.JSONDecodeError):
        return None


def capture_session(name, signal_dir, out_dir, screenshot, manifest, rotate=None, report=print,
                    clock=time.time, sleep=time.sleep, alive=None, alive_every=10):
    """Run the loop for one session. Returns {"session", "seconds", "done", "steps": [...]}.

    A step whose signal does not come within two timeouts is recorded as missing and the loop goes on;
    after `max_missing` in a row the session is abandoned. A screenshot is attempted up to three times.
    `alive`, if given, is asked every `alive_every` seconds while waiting: it returns None while the app runs,
    or a sentence saying why it does not, which ends the session at once instead of after the timeouts.
    """
    signals, keys = manifest["signals"], manifest["info_keys"]
    os.makedirs(os.path.join(out_dir, name), exist_ok=True)
    started = previous = clock()
    steps, done, missing, n = [], None, 0, 0
    done_path = os.path.join(signal_dir, signals["done"])

    while n < manifest["max_steps"]:
        ready_path = os.path.join(signal_dir, signals["ready"].format(n=n))
        gone = None
        for _ in range(2):
            limit = clock() + manifest["step_timeout"]
            asked = clock()
            while not os.path.exists(ready_path) and not os.path.exists(done_path) and clock() < limit:
                if alive and clock() - asked >= alive_every:
                    asked = clock()
                    gone = alive()
                    if gone:
                        break
                sleep(0.04)
            if os.path.exists(ready_path) or os.path.exists(done_path) or gone:
                break
        if gone and not os.path.exists(ready_path) and not os.path.exists(done_path):
            report(f"{name} {n:03d}: {gone}")
            done = {"error": gone}
            break
        if not os.path.exists(ready_path):
            if os.path.exists(done_path):
                done = _read_json(done_path) or {}
                break
            missing += 1
            steps.append({"n": n, "session": name, "id": None, "file": None, "error": "no signal"})
            report(f"{name} {n:03d}: no signal, moving on")
            if missing >= manifest["max_missing"]:
                done = {"error": f"{missing} steps in a row without a signal"}
                break
            n += 1
            continue
        missing = 0
        info = None
        for _ in range(25):           # the app may still be writing the file
            info = _read_json(ready_path)
            if info is not None:
                break
            sleep(0.04)
        info = info or {}
        step_id = SAFE.sub("-", str(info.get(keys["id"], "step"))).strip("-") or "step"
        rel = f"{name}/{n:03d}-{step_id}.png"
        path = os.path.join(out_dir, rel)
        t, ok = clock(), False
        for _ in range(3):
            if os.path.exists(path):
                os.remove(path)
            screenshot(path)
            if png_size(path) != (0, 0):
                ok = True
                break
        shot = clock() - t
        with open(os.path.join(signal_dir, signals["ack"].format(n=n)), "w"):
            pass
        if ok and rotate:
            degrees = needs_rotation(info, keys, png_size(path))
            if degrees:
                rotate(path, degrees)
        steps.append({"n": n, "session": name, "id": step_id, "file": rel if ok else None,
                      "seconds": round(clock() - previous, 2), "capture_seconds": round(shot, 2), "at": round(t, 2), "info": info,
                      **({} if ok else {"error": "screenshot failed"})})
        report(f"{name} {n:03d}: " + ("captured" if ok else "SCREENSHOT FAILED") + f" in {shot:.1f} s")
        previous = clock()
        n += 1
    else:
        done = {"error": f"stopped after {manifest['max_steps']} steps"}
    return {"session": name, "seconds": round(clock() - started, 1), "done": done, "steps": steps}


def dark_share(path):
    """Share of near-black pixels in a screenshot (brightest channel under 10 of 255), measured on the image
    reduced eight times. Needs Pillow."""
    from PIL import Image, ImageChops
    with Image.open(path) as im:
        r, g, b = im.convert("RGB").reduce(8).split()
    h = ImageChops.lighter(ImageChops.lighter(r, g), b).histogram()
    return sum(h[:10]) / sum(h)


def flag_black(result, out_dir, max_share, report=print, measure=None):
    """Fail the steps of a session whose screenshot is almost entirely black (manifest `max_black`).

    An app that says a screen is ready and stable can still be showing nothing: a black frame does not move.
    Each checked step gets `black` (its share of near-black pixels); over `max_share`, an `error` too.
    Returns None, or a sentence saying why nothing was checked."""
    if measure is None:
        try:
            import PIL  # noqa: F401
        except ImportError:
            return "max_black: screenshots not checked, Pillow is not installed where the results are collected"
        measure = dark_share
    for step in result["steps"]:
        if not step.get("file"):
            continue
        share = measure(os.path.join(out_dir, step["file"]))
        step["black"] = round(share, 3)
        if share > max_share and not step.get("error"):
            step["error"] = f"screenshot almost entirely black ({round(share * 100)} % of pixels)"
            report(f"{result['session']} {step['n']:03d}: {step['error']}")
    return None


def flag_slow(result, limit, report=print):
    """Fail the steps of a session that took longer than `limit` seconds (manifest `max_step_seconds`).

    The time is the runner's own (`seconds`: from the previous acknowledgement to the screenshot), so a step the app
    believes quick but that only reaches the screen late is caught too. The first step of a session also counts the
    app's launch, and is not judged."""
    for step in result["steps"][1:]:
        seconds = step.get("seconds")
        if step.get("file") and seconds is not None and seconds > limit and not step.get("error"):
            step["error"] = f"took {seconds:.1f} s, over the {limit:g} s limit (max_step_seconds)"
            report(f"{result['session']} {step['n']:03d}: {step['error']}")


PASSED, STEP_ERRORS, INCOMPLETE = "passed", "step-errors", "incomplete"
# what `irw run` and `irw submit` exit with, by status (docs/payload.md, "Results")
EXIT_CODES = {PASSED: 0, INCOMPLETE: 1, STEP_ERRORS: 4}


def session_status(result, error_key="error"):
    """How a session went, from best to worst:

    passed       the app finished cleanly, every step it announced has its screenshot, no step failed a check
    step-errors  the app finished cleanly and every step has its screenshot, but some step failed a check
                 (a black screen, a time limit)
    incomplete   a screenshot is missing, or the session did not finish: the app reported an error in its done
                 file, stopped signalling, died, or ran into max_steps
    """
    done = result.get("done")
    if (not result["steps"] or done is None or "error" in done or error_key in done
            or not all(s.get("file") for s in result["steps"])):
        return INCOMPLETE
    if any(s.get("error") for s in result["steps"]):
        return STEP_ERRORS
    return PASSED


def session_ok(result, error_key="error"):
    """A session succeeded if the app finished cleanly, every step it announced has its screenshot, and no step
    failed a check."""
    return session_status(result, error_key) == PASSED


def worst(statuses):
    """The status of a run from those of its sessions (none at all: incomplete)."""
    statuses = set(statuses)
    if not statuses or INCOMPLETE in statuses:
        return INCOMPLETE
    return STEP_ERRORS if STEP_ERRORS in statuses else PASSED
