"""The caller's side: hand a payload to a run on GitHub Actions and bring the results back.

Works from any machine with git, the GitHub CLI (`gh`) and openssl. The payload travels through a git
repository of yours (private if the app is), on a throwaway branch that is deleted once the run is over.
"""
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time

from . import crypto
from .manifest import load

PART_SIZE = 90 * 1024 * 1024      # GitHub refuses files over 100 MB


class ClientError(RuntimeError):
    pass


def _run(*args, cwd=None, check=True, env=None):
    r = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, env=env)
    if check and r.returncode != 0:
        raise ClientError(f"{' '.join(args[:3])} failed: {(r.stderr or r.stdout).strip()[-400:]}")
    return r


def _gh(*args, retries=5):
    """gh, retried on the API's passing failures."""
    for attempt in range(retries + 1):
        r = _run("gh", *args, check=False)
        if r.returncode == 0:
            return r.stdout
        transient = any(t in r.stderr for t in ("HTTP 5", "timeout", "timed out", "connection reset", "unexpected EOF"))
        if not transient or attempt == retries:
            raise ClientError(f"gh {' '.join(args[:3])} failed: {r.stderr.strip()[-400:]}")
        time.sleep(10 * (attempt + 1))


def split_large_files(directory, part_size=PART_SIZE):
    """Replace every file larger than part_size by name.part-000, name.part-001… (the runner joins them)."""
    for root, _, files in os.walk(directory):
        for name in files:
            path = os.path.join(root, name)
            if os.path.islink(path) or os.path.getsize(path) <= part_size:
                continue
            with open(path, "rb") as src:
                n = 0
                while True:
                    chunk = src.read(part_size)
                    if not chunk:
                        break
                    with open(f"{path}.part-{n:03d}", "wb") as out:
                        out.write(chunk)
                    n += 1
            os.remove(path)


def push_branch(directory, remote, branch):
    """Push the content of a directory as the single commit of a branch."""
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "payload")
        shutil.copytree(directory, work, symlinks=True)
        split_large_files(work)
        env = dict(os.environ, GIT_AUTHOR_NAME="irw", GIT_AUTHOR_EMAIL="irw@localhost", GIT_COMMITTER_NAME="irw", GIT_COMMITTER_EMAIL="irw@localhost")
        _run("git", "init", "-q", "-b", "payload", cwd=work)
        _run("git", "add", "-A", cwd=work)
        _run("git", "commit", "-q", "-m", "payload", cwd=work, env=env)
        _run("git", "push", "-q", "--force", remote, f"payload:refs/heads/{branch}", cwd=work)


def delete_branch(remote, branch):
    _run("git", "push", "-q", remote, f":refs/heads/{branch}", check=False)


def submit(payload_dir, repo, remote, out_dir, private_key=None, runs_on="macos-latest", timeout=40 * 60,
           keep_artifact=False, split=True, report=print):
    """Run a payload and put its results in out_dir. Returns the run's conclusion ("success", "failure"…)."""
    manifest = load(payload_dir, layers_fetched=False)
    if manifest["encrypt_to"] and not private_key:
        raise ClientError("this payload seals its results: pass the private key that opens them")
    if os.path.exists(out_dir) and os.listdir(out_dir):
        raise ClientError(f"{out_dir} is not empty")
    branch = "run/" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(4)
    push_branch(payload_dir, remote, branch)
    report(f"payload pushed as {branch}")
    try:
        # one machine per session by default: two simulators side by side need more memory than a standard runner has
        names = [s["name"] for s in manifest["sessions"]] if split and len(manifest["sessions"]) > 1 else ["all"]
        _gh("workflow", "run", "run.yml", "-R", repo, "-f", f"ref={branch}", "-f", f"runs_on={runs_on}",
            "-f", "sessions=" + json.dumps(names))
        run_id = None
        for _ in range(40):
            time.sleep(3)
            runs = json.loads(_gh("run", "list", "-R", repo, "--workflow", "run.yml", "-L", "20", "--json", "databaseId,displayTitle"))
            hit = [r["databaseId"] for r in runs if r["displayTitle"] == branch]
            if hit:
                run_id = str(hit[0])
                break
        if not run_id:
            raise ClientError("the run did not start")
        report(f"run {run_id}: https://github.com/{repo}/actions/runs/{run_id}")
        started = time.time()
        while True:
            state = json.loads(_gh("run", "view", run_id, "-R", repo, "--json", "status,conclusion"))
            if state["status"] == "completed":
                break
            if time.time() - started > timeout:
                _gh("run", "cancel", run_id, "-R", repo)
                report("timed out: cancelled")
                time.sleep(20)
            time.sleep(15)
        conclusion = state["conclusion"] or "unknown"
        report(f"run {run_id}: {conclusion}")
    finally:
        delete_branch(remote, branch)

    with tempfile.TemporaryDirectory() as tmp:
        r = _run("gh", "run", "download", run_id, "-R", repo, "-D", tmp, check=False)
        parts = sorted(d for d in os.listdir(tmp) if d.startswith("results-")) if r.returncode == 0 else []
        if not parts:
            raise ClientError(f"run {run_id} ({conclusion}) left no results: {r.stderr.strip()[-200:]}")
        opened = []
        for part in parts:
            target = os.path.join(tmp, "opened-" + part)
            if manifest["encrypt_to"]:
                crypto.unseal(os.path.join(tmp, part), private_key, target)
            else:
                os.rename(os.path.join(tmp, part), target)
            opened.append((part[len("results-"):], target))
        merge(opened, out_dir)
        missing = [n for n in names if n != "all" and n not in [p for p, _ in opened]]
        if missing:
            report("no results for: " + ", ".join(missing))
    if not keep_artifact:
        artifacts = json.loads(_gh("api", f"repos/{repo}/actions/runs/{run_id}/artifacts"))["artifacts"]
        for a in artifacts:
            _gh("api", "-X", "DELETE", f"repos/{repo}/actions/artifacts/{a['id']}")
    return conclusion


def merge(parts, out_dir):
    """Put the results of several machines, [(name, directory)], together as if one had produced them."""
    os.makedirs(os.path.join(out_dir, "logs"), exist_ok=True)
    index = {"run": None, "timings": {}, "sessions": {}, "steps": []}
    for name, directory in parts:
        path = os.path.join(directory, "index.json")
        if os.path.exists(path):
            with open(path) as f:
                one = json.load(f)
            index["run"] = one.get("run") or index["run"]
            index["timings"] = one.get("timings", {}) if len(parts) == 1 else {**index["timings"], name: one.get("timings", {})}
            index["sessions"].update(one.get("sessions", {}))
            index["steps"] += one.get("steps", [])
        logs = os.path.join(directory, "logs")
        for log in sorted(os.listdir(logs)) if os.path.isdir(logs) else []:
            target = log if len(parts) == 1 or name in log else f"{os.path.splitext(log)[0]}-{name}{os.path.splitext(log)[1]}"
            shutil.move(os.path.join(logs, log), os.path.join(out_dir, "logs", target))
        for entry in sorted(os.listdir(directory)):
            source = os.path.join(directory, entry)
            if os.path.isdir(source) and entry != "logs" and not os.path.exists(os.path.join(out_dir, entry)):
                shutil.move(source, os.path.join(out_dir, entry))
    with open(os.path.join(out_dir, "index.json"), "w") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)


def fetch(dest, remote, ref, ssh_key=None):
    """On the runner: clone the payload branch (and the layers its manifest names) into dest."""
    os.makedirs(dest, exist_ok=True)
    env, key_path = dict(os.environ), None
    try:
        if ssh_key:
            fd, key_path = tempfile.mkstemp(prefix="irw-key-")
            with os.fdopen(fd, "w") as f:
                f.write(ssh_key.strip() + "\n")
            os.chmod(key_path, 0o600)
            env["GIT_SSH_COMMAND"] = f"ssh -i {key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"

        def pull(branch, into):
            os.makedirs(into, exist_ok=True)
            _run("git", "init", "-q", cwd=into)
            _run("git", "fetch", "-q", "--depth", "1", remote, f"refs/heads/{branch}", cwd=into, env=env)
            _run("git", "checkout", "-q", "FETCH_HEAD", cwd=into)
            shutil.rmtree(os.path.join(into, ".git"))

        pull(ref, dest)
        with open(os.path.join(dest, "manifest.json")) as f:
            layers = json.load(f).get("layers", [])
        for i, layer in enumerate(layers if isinstance(layers, list) else []):
            with tempfile.TemporaryDirectory() as tmp:
                pull(str(layer), os.path.join(tmp, "layer"))
                # a layer never overwrites what the payload itself brought
                for root, _, files in os.walk(os.path.join(tmp, "layer")):
                    for name in files:
                        src = os.path.join(root, name)
                        target = os.path.join(dest, os.path.relpath(src, os.path.join(tmp, "layer")))
                        if not os.path.exists(target):
                            os.makedirs(os.path.dirname(target), exist_ok=True)
                            shutil.move(src, target)
    finally:
        if key_path:
            os.remove(key_path)
