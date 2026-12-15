"""What a run's results say about its steps: one row per step, the slowest ones, and the table written next to
index.json (`timing.tsv`). Plain data, so it runs anywhere: after a run, after `submit`, or on old results
(`irw report`)."""
import json
import os
import shutil
import sys
import time

from . import capture

TABLE = "timing.tsv"
COLUMNS = ("session", "n", "id", "seconds", "capture_seconds", "status", "error")


def rows(index):
    """One dict per step of index.json, in its order. `status` is ok, error (a screenshot, and a check that
    failed) or missing (no screenshot)."""
    out = []
    for s in index.get("steps", []):
        status = "missing" if not s.get("file") else "error" if s.get("error") else "ok"
        out.append({"session": s.get("session"), "n": s.get("n"), "id": s.get("id"), "seconds": s.get("seconds"),
                    "capture_seconds": s.get("capture_seconds"), "status": status, "error": s.get("error")})
    return out


def write_table(index, out_dir):
    """timing.tsv: a header line, then one tab-separated line per step (empty cells for what a step does not have)."""
    def cell(v):
        return "" if v is None else str(v).replace("\t", " ").replace("\n", " ")
    with open(os.path.join(out_dir, TABLE), "w") as f:
        f.write("\t".join(COLUMNS) + "\n")
        for r in rows(index):
            f.write("\t".join(cell(r[c]) for c in COLUMNS) + "\n")


def slowest(index, count):
    """The `count` steps that took longest, slowest first (steps without a time left out)."""
    timed = [r for r in rows(index) if isinstance(r["seconds"], (int, float))]
    return sorted(timed, key=lambda r: -r["seconds"])[:max(0, count)]


def slowest_lines(index, count, ids=True):
    """The slowest steps, as lines to print. Without ids (a quiet run), only session and number."""
    top = slowest(index, count)
    if not top:
        return []
    lines = [f"slowest step{'s' if len(top) > 1 else ''}:"]
    for r in top:
        name = f" {r['id']}" if ids and r["id"] else ""
        mark = "" if r["status"] == "ok" else f" ({r['status']})"
        lines.append(f"  {r['seconds']:7.1f} s  {r['session']} {r['n']:03d}{name}{mark}")
    return lines


class ResultsError(ValueError):
    pass


def load(results_dir):
    path = os.path.join(results_dir, "index.json")
    try:
        with open(path) as f:
            index = json.load(f)
    except (OSError, ValueError) as e:
        raise ResultsError(f"{path}: not readable results ({e})")
    if not isinstance(index, dict) or not isinstance(index.get("steps"), list):
        raise ResultsError(f"{path}: not the index of a run")
    return index


def command(results_dir, count=10, as_json=False, write=False):
    """`irw report`: the status, the slowest steps and the steps that are not ok, of results already there."""
    try:
        index = load(results_dir)
    except ResultsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if write:
        write_table(index, results_dir)
    if as_json:
        print(json.dumps({"status": index.get("status"), "steps": rows(index)}, ensure_ascii=False, indent=1))
        return 0
    print(f"status: {index.get('status', 'not recorded (results older than 0.5.0)')}")
    for name, v in index.get("sessions", {}).items():
        print(f"  {name}: {v.get('captured')}/{v.get('steps')} captured, {v.get('seconds')} s"
              + (f", {v['status']}" if v.get("status") else ""))
    for line in slowest_lines(index, count):
        print(line)
    bad = [r for r in rows(index) if r["status"] != "ok"]
    if bad:
        print("not ok:")
        for r in bad:
            print(f"  {r['session']} {r['n']:03d} {r['id'] or ''}: {r['error'] or r['status']}")
    return 0


def session_statuses(index, error_key="error"):
    """{session: status} of an index: the recorded status, or the one its steps give (results older than 0.5.0)."""
    out = {}
    for name, v in index.get("sessions", {}).items():
        steps = [s for s in index.get("steps", []) if s.get("session") == name]
        out[name] = v.get("status") or capture.session_status({"steps": steps, "done": v.get("done")}, error_key)
    return out


def to_run_again(index, planned, error_key="error"):
    """The sessions of `planned` (in its order) that did not pass in an index, or are not in it."""
    statuses = session_statuses(index, error_key)
    return [n for n in planned if statuses.get(n) != capture.PASSED]


def merge(base_dir, newer_dir):
    """Put the sessions of newer results in place of the same sessions of older ones, in base_dir.

    Screenshots, steps and session entries of those sessions are replaced; the other sessions stay as they were.
    The logs of newer_dir are copied over base_dir's (their runner.txt is appended to base_dir's). index.json gets
    the status of the whole, and `reruns` says which sessions came later, with their timings. Returns the index."""
    base, newer = load(base_dir), load(newer_dir)
    names = list(newer.get("sessions", {}))
    for name in names:
        shutil.rmtree(os.path.join(base_dir, name), ignore_errors=True)
        if os.path.isdir(os.path.join(newer_dir, name)):
            shutil.copytree(os.path.join(newer_dir, name), os.path.join(base_dir, name))
    logs, new_logs = os.path.join(base_dir, "logs"), os.path.join(newer_dir, "logs")
    os.makedirs(logs, exist_ok=True)
    for f in sorted(os.listdir(new_logs)) if os.path.isdir(new_logs) else []:
        if f == "runner.txt":
            with open(os.path.join(new_logs, f)) as src, open(os.path.join(logs, f), "a") as out:
                out.write(f"\n---- run again ({', '.join(names)}), {time.strftime('%Y-%m-%d %H:%M:%S')}\n" + src.read())
        elif os.path.isfile(os.path.join(new_logs, f)):
            shutil.copy(os.path.join(new_logs, f), os.path.join(logs, f))
    sessions = {n: v for n, v in base.get("sessions", {}).items() if n not in names}
    sessions.update(newer.get("sessions", {}))
    order = list(base.get("planned") or base.get("sessions", {}))
    order += [n for n in list(newer.get("planned") or []) + names if n not in order]
    rank = {n: i for i, n in enumerate(order)}
    steps = [s for s in base.get("steps", []) if s.get("session") not in names] + newer.get("steps", [])
    steps.sort(key=lambda s: rank.get(s.get("session"), len(rank)))      # stable: each session keeps its order
    merged = {**base, "sessions": {n: sessions[n] for n in sorted(sessions, key=lambda n: rank.get(n, len(rank)))},
              "steps": steps, "planned": order}
    statuses = session_statuses(merged)
    merged["status"] = capture.worst(statuses.values())
    if any(n not in statuses for n in order):
        merged["status"] = capture.INCOMPLETE
    merged["reruns"] = base.get("reruns", []) + [{"sessions": names, "timings": newer.get("timings"),
                                                  **({"run": newer["run"]} if newer.get("run") else {})}]
    with open(os.path.join(base_dir, "index.json"), "w") as f:
        json.dump(merged, f, ensure_ascii=False, indent=1)
    write_table(merged, base_dir)
    return merged
