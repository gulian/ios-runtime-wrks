"""`irw compare RUN REFERENCE`: pair the screenshots of two results by session and step id, and say which are
identical, nearly identical, different or missing.

Two screenshots are reduced to the same width, in grey; a pixel counts when it differs by more than `pixel` levels
(of 255), and the pair is near-identical while the share of such pixels is at most `threshold`. Regions to leave out
(a clock, a status bar) are given as fractions of the screen. Needs Pillow for anything but byte-identical files;
without it the other pairs are reported as not compared.
"""
import concurrent.futures
import hashlib
import json
import os
import sys

from .report import ResultsError, load

IDENTICAL, NEAR, DIFFERENT, MISSING, UNKNOWN = "identical", "near-identical", "different", "missing", "not-compared"
ORDER = (IDENTICAL, NEAR, DIFFERENT, MISSING, UNKNOWN)


def keyed(index, sessions=None):
    """{(session, id, k): step} for the steps of an index, k counting the steps of a session sharing an id. A step
    without an id (it never signalled) has no name to be paired by, and is left out."""
    out, seen = {}, {}
    for s in index.get("steps", []):
        if s.get("id") is None or (sessions and s.get("session") not in sessions):
            continue
        k = seen.get((s["session"], s["id"]), 0)
        seen[(s["session"], s["id"])] = k + 1
        out[(s["session"], s["id"], k)] = s
    return out


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.digest()


def difference(a, b, width=300, pixel=24, ignore=()):
    """(same pixels, share of differing pixels, reason or None) for two image files. Needs Pillow.

    Sizes of different proportions give (False, 1.0, reason)."""
    from PIL import Image, ImageChops, ImageDraw
    with Image.open(a) as ia, Image.open(b) as ib:
        if ia.size == ib.size and ImageChops.difference(ia.convert("RGB"), ib.convert("RGB")).getbbox() is None:
            return True, 0.0, None
        if abs(ia.size[0] / ia.size[1] - ib.size[0] / ib.size[1]) > 0.01:
            return False, 1.0, f"sizes differ: {ia.size[0]}x{ia.size[1]} and {ib.size[0]}x{ib.size[1]}"
        height = max(1, round(ia.size[1] * width / ia.size[0]))
        ra, rb = (i.convert("L").resize((width, height)) for i in (ia, ib))
    diff = ImageChops.difference(ra, rb)
    if ignore:
        draw = ImageDraw.Draw(diff)
        for x0, y0, x1, y1 in ignore:
            draw.rectangle([round(x0 * width), round(y0 * height), round(x1 * width) - 1, round(y1 * height) - 1], fill=0)
    histogram = diff.histogram()
    return False, sum(histogram[pixel + 1:]) / (width * height), None


def default_jobs():
    """How many pairs are compared at once by default: one per processor, at most 8."""
    return max(1, min(8, os.cpu_count() or 1))


def judge(pair):
    """(status, share or None, reason or None) for one pair of files that both exist: pair is (run file, reference
    file, width, pixel, ignore, threshold, pillow). A plain function of its arguments, so it can run in a worker process."""
    pa, pb, width, pixel, ignore, threshold, pillow = pair
    if digest(pa) == digest(pb):
        return IDENTICAL, 0.0, None
    if not pillow:
        return UNKNOWN, None, None
    same, share, reason = difference(pa, pb, width, pixel, ignore)
    return (IDENTICAL if same else NEAR if share <= threshold and not reason else DIFFERENT), round(share, 5), reason


def compare(run_dir, reference_dir, threshold=0.002, pixel=24, width=300, ignore=(), sessions=None, jobs=1):
    """A report: {"counts": {status: n}, "steps": [{session, id, status, share, run, reference, ...}], ...}.

    jobs: how many pairs are compared at once, each in a process of its own (decoding two screenshots takes a tenth
    of a second or more, and a run can have hundreds of them)."""
    run, ref = load(run_dir), load(reference_dir)
    a, b = keyed(run, sessions), keyed(ref, sessions)
    try:
        import PIL  # noqa: F401
        pillow = True
    except ImportError:
        pillow = False
    steps, todo = [], []
    for key in list(b) + [k for k in a if k not in b]:
        session, step_id, k = key
        mine, theirs = a.get(key), b.get(key)
        entry = {"session": session, "id": step_id, **({"occurrence": k + 1} if k else {}),
                 "run": (mine or {}).get("file"), "reference": (theirs or {}).get("file")}
        if not entry["run"] or not entry["reference"]:
            entry["status"] = MISSING
            entry["missing_in"] = "both" if not entry["run"] and not entry["reference"] else "run" if not entry["run"] else "reference"
        else:
            pa, pb = os.path.join(run_dir, entry["run"]), os.path.join(reference_dir, entry["reference"])
            if not os.path.isfile(pa) or not os.path.isfile(pb):
                entry["status"], entry["missing_in"] = MISSING, "run" if not os.path.isfile(pa) else "reference"
            else:
                todo.append((entry, (pa, pb, width, pixel, tuple(ignore), threshold, pillow)))
        steps.append(entry)
    pairs = [p for _, p in todo]
    if jobs > 1 and len(pairs) > 1:
        with concurrent.futures.ProcessPoolExecutor(max_workers=min(jobs, len(pairs))) as pool:
            verdicts = list(pool.map(judge, pairs, chunksize=max(1, len(pairs) // (4 * jobs))))
    else:
        verdicts = [judge(p) for p in pairs]
    for (entry, _), (status, share, reason) in zip(todo, verdicts):
        entry["status"] = status
        if share is not None:
            entry["share"] = share
        if reason:
            entry["reason"] = reason
    counts = {s: sum(1 for e in steps if e["status"] == s) for s in ORDER}
    return {"run": run_dir, "reference": reference_dir, "threshold": threshold, "pixel": pixel, "width": width,
            "ignore": [list(r) for r in ignore], "pillow": pillow, "counts": counts, "steps": steps}


def text(result):
    c = result["counts"]
    lines = [f"compared {len(result['steps'])} steps: " + ", ".join(f"{c[s]} {s}" for s in ORDER if c[s] or s != UNKNOWN)]
    for status in (DIFFERENT, NEAR, MISSING, UNKNOWN):
        hits = [e for e in result["steps"] if e["status"] == status]
        if not hits:
            continue
        lines.append(f"{status}:")
        hits = sorted(hits, key=lambda e: -e.get("share", 0))
        for e in hits:
            name = f"{e['session']} {e['id']}" + (f" #{e['occurrence']}" if "occurrence" in e else "")
            if status == MISSING:
                lines.append(f"  {name}  (no screenshot in the {e['missing_in']})")
            elif status == UNKNOWN:
                lines.append(f"  {name}")
            else:
                lines.append(f"  {name}  {e['share'] * 100:.2f} %" + (f"  ({e['reason']})" if e.get("reason") else ""))
    if not result["pillow"] and c[UNKNOWN]:
        lines.append("Pillow is not installed: only byte-identical screenshots could be compared (pip install Pillow)")
    return lines


def parse_region(value):
    """"x0,y0,x1,y1" in fractions of the screen, such as "0,0,1,0.05" for a status bar."""
    try:
        r = tuple(float(v) for v in value.split(","))
    except ValueError:
        r = ()
    if len(r) != 4 or not (0 <= r[0] < r[2] <= 1 and 0 <= r[1] < r[3] <= 1):
        raise ValueError(f"--ignore {value!r}: x0,y0,x1,y1 in fractions of the screen, such as 0,0,1,0.05")
    return r


def command(run_dir, reference_dir, threshold, pixel, width, ignore, sessions, as_json, jobs=1):
    """Exit code: 0 when every pair is identical or nearly so, 1 when some differ or are missing, 2 when some could
    not be compared (no Pillow) or the input is wrong."""
    try:
        if not 0 <= threshold < 1 or not 0 <= pixel < 255 or width < 8 or jobs < 1:
            raise ValueError("--threshold is a share between 0 and 1, --pixel a level between 0 and 254, --width 8 or more, "
                             "--jobs 1 or more")
        regions = [parse_region(r) for r in ignore or []]
        result = compare(run_dir, reference_dir, threshold, pixel, width, regions, sessions, jobs)
    except (ValueError, ResultsError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if as_json == "-":
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        if as_json:
            with open(as_json, "w") as f:
                json.dump(result, f, ensure_ascii=False, indent=1)
        print("\n".join(text(result)))
    c = result["counts"]
    return 2 if c[UNKNOWN] else 1 if c[DIFFERENT] or c[MISSING] else 0
