"""What a run's results say about its steps: one row per step, the slowest ones, and the table written next to
index.json (`timing.tsv`). Plain data, so it runs anywhere: after a run, after `submit`, or on old results
(`irw report`)."""
import json
import os
import sys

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
