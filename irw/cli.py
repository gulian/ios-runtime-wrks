"""Command line: `python3 -m irw <command>`."""
import argparse
import os
import sys

from . import __version__, capture, client, crypto
from .manifest import ManifestError, load
from .report import ResultsError

NO_RUNNER = 3      # submit: some session never got a machine (the others' results, if any, are in --out)
# submit: the results' status, or the run's conclusion when the runner did not record one; run: capture.EXIT_CODES
SUBMIT_EXIT = {**capture.EXIT_CODES, "success": 0, "no-runner": NO_RUNNER}


def rerun(a):
    """The sessions --rerun asks for: those of the manifest that did not pass in the earlier results ([] if all did,
    None after an error)."""
    if a.session:
        print("error: --rerun chooses the sessions itself, without --session", file=sys.stderr)
        return None
    from . import report
    m = load(a.payload, layers_fetched=False)
    names = report.to_run_again(report.load(a.rerun), [s["name"] for s in m["sessions"]], m["info_keys"]["error"])
    print(f"running again: {', '.join(names)}" if names else f"every session passed in {a.rerun}: nothing to run again")
    return names


def main(argv=None):
    p = argparse.ArgumentParser(prog="irw", description="Run an iOS app in the Simulator on a CI Mac (or x86sim on Linux) and bring back screenshots.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("check", help="validate a payload directory")
    c.add_argument("payload")

    c = sub.add_parser("run", help="run a payload here and write results (a Mac, or Linux with x86sim)")
    c.add_argument("payload")
    c.add_argument("out")
    c.add_argument("--session", action="append", metavar="NAME", help="run only this session of the manifest (repeatable)")
    c.add_argument("--rerun", metavar="RESULTS",
                   help="run only the sessions that did not pass in these earlier results (irw merge puts them back together)")
    c.add_argument("--backend", choices=("simulator", "x86sim"), default="simulator" if sys.platform == "darwin" else "x86sim",
                   help="Apple's Simulator (macOS, the default there) or x86sim (Linux, the default there; docs/local-linux.md)")
    c.add_argument("--slowest", type=int, default=5, metavar="N", help="list the N slowest steps at the end (default: 5; 0: none)")

    c = sub.add_parser("report", help="status, slowest steps and failed steps of results already there")
    c.add_argument("results")
    c.add_argument("--slowest", type=int, default=10, metavar="N", help="how many of the slowest steps to list (default: 10)")
    c.add_argument("--json", action="store_true", help="every step as JSON: session, n, id, seconds, status, error")
    c.add_argument("--table", action="store_true", help="also write timing.tsv into the results (for results older than 0.7.0)")

    c = sub.add_parser("merge", help="put the sessions of newer results in place of the same sessions of older ones")
    c.add_argument("results", help="the older results, updated in place")
    c.add_argument("newer", help="results of some sessions run again (run --session or --rerun)")

    c = sub.add_parser("compare", help="pair the screenshots of two results by session and step id, and say what changed")
    c.add_argument("run", help="results to check")
    c.add_argument("reference", help="results to compare them with")
    c.add_argument("--threshold", type=float, default=0.002, metavar="SHARE",
                   help="share of differing pixels up to which a pair is near-identical (default: 0.002, 0.2 %%)")
    c.add_argument("--pixel", type=int, default=24, metavar="LEVEL",
                   help="grey levels (of 255) a pixel must move by to count as differing (default: 24)")
    c.add_argument("--width", type=int, default=300, help="width both screenshots are reduced to before comparing (default: 300)")
    c.add_argument("--ignore", action="append", metavar="X0,Y0,X1,Y1",
                   help="a region left out, in fractions of the screen, such as 0,0,1,0.05 for the status bar (repeatable)")
    c.add_argument("--session", action="append", metavar="NAME", help="compare only this session (repeatable)")
    c.add_argument("--json", metavar="FILE", help="also write the comparison as JSON to FILE; - prints only the JSON")
    c.add_argument("--jobs", type=int, default=None, metavar="N",
                   help="pairs compared at once, each in a process of its own (default: one per processor, at most 8)")

    c = sub.add_parser("x86sim", help="[on Linux] the local devices of the x86sim backend")
    c.add_argument("action", choices=("status", "stop"), help="status: devices, locks, units; stop: stop the devices now if no call holds them")

    c = sub.add_parser("fetch", help="[on the runner] clone the payload named by PAYLOAD_REPO and PAYLOAD_REF")
    c.add_argument("dest")

    c = sub.add_parser("keygen", help="create the key pair that seals and opens results")
    c.add_argument("private")
    c.add_argument("public")

    c = sub.add_parser("open", help="decrypt sealed results")
    c.add_argument("sealed")
    c.add_argument("out")
    c.add_argument("--key", required=True)

    c = sub.add_parser("layer", help="push a directory of large, rarely changing files as a reusable layer")
    c.add_argument("directory")
    c.add_argument("--remote", required=True, help="git URL of the payload repository")
    c.add_argument("--name", required=True, help="branch name of the layer")

    c = sub.add_parser("submit", help="run a payload on GitHub Actions and download its results")
    c.add_argument("payload")
    c.add_argument("--repo", required=True, help="owner/name of the repository holding this workflow")
    c.add_argument("--remote", required=True, help="git URL of the payload repository")
    c.add_argument("--out", required=True, help="empty directory that receives the results")
    c.add_argument("--key", help="private key, when the payload seals its results")
    c.add_argument("--runs-on", default="macos-latest", help="runner label (default: macos-latest)")
    c.add_argument("--together", action="store_true", help="run every session on one machine instead of one machine each")
    c.add_argument("--session", action="append", metavar="NAME", help="run only this session (repeatable)")
    c.add_argument("--rerun", metavar="RESULTS", help="run only the sessions that did not pass in these earlier results")
    c.add_argument("--keep-artifact", action="store_true", help="leave the artifact on GitHub after downloading it")
    c.add_argument("--slowest", type=int, default=5, metavar="N", help="list the N slowest steps at the end (default: 5; 0: none)")
    c.add_argument("--queue-timeout", type=float, default=15, metavar="MINUTES",
                   help="cancel the run when a job has waited this long for a runner and none is running (default: 15; 0: wait as long as GitHub does)")

    a = p.parse_args(argv)
    try:
        if a.command == "check":
            m = load(a.payload, layers_fetched=False)
            print(f"ok: {len(m['sessions'])} session(s), device {' or '.join(m['device'])}")
        elif a.command == "run":
            from . import runner
            only = None if not a.session or "all" in a.session else [n for n in a.session if n]
            if a.rerun:
                only = rerun(a)
                if not only:
                    return 0 if only == [] else 2
            if a.backend == "x86sim":
                from . import x86sim
                return runner.run(a.payload, a.out, only, backend=x86sim.X86simRun, slowest=a.slowest)
            return runner.run(a.payload, a.out, only, slowest=a.slowest)
        elif a.command == "report":
            from . import report
            return report.command(a.results, count=a.slowest, as_json=a.json, write=a.table)
        elif a.command == "merge":
            from . import report
            index = report.merge(a.results, a.newer)
            print(f"{a.results}: {', '.join(index['reruns'][-1]['sessions'])} replaced; status {index['status']}")
            return capture.EXIT_CODES[index["status"]]
        elif a.command == "compare":
            from . import compare
            return compare.command(a.run, a.reference, a.threshold, a.pixel, a.width, a.ignore, a.session, a.json,
                                   compare.default_jobs() if a.jobs is None else a.jobs)
        elif a.command == "x86sim":
            from . import x86sim
            return x86sim.command(a.action)
        elif a.command == "fetch":
            remote, ref = os.environ.get("PAYLOAD_REPO"), os.environ.get("PAYLOAD_REF")
            if not remote or not ref:
                print("PAYLOAD_REPO and PAYLOAD_REF must be set", file=sys.stderr)
                return 2
            client.fetch(a.dest, remote, ref, os.environ.get("PAYLOAD_SSH_KEY"))
        elif a.command == "keygen":
            crypto.keygen(a.private, a.public)
            print(f"private key: {a.private} (keep it), public key: {a.public} (ship it in the payload)")
        elif a.command == "open":
            crypto.unseal(a.sealed, a.key, a.out)
        elif a.command == "layer":
            client.push_branch(a.directory, a.remote, a.name)
            print(f"layer pushed as {a.name}")
        elif a.command == "submit":
            if a.rerun:
                a.session = rerun(a)
                if not a.session:
                    return 0 if a.session == [] else 2
            conclusion = client.submit(a.payload, a.repo, a.remote, a.out, private_key=a.key, runs_on=a.runs_on,
                                       keep_artifact=a.keep_artifact, split=not a.together,
                                       queue_timeout=a.queue_timeout * 60 if a.queue_timeout > 0 else None, only=a.session,
                                       slowest=a.slowest)
            return SUBMIT_EXIT.get(conclusion, capture.EXIT_CODES[capture.INCOMPLETE])
    except client.NoRunner as e:
        print(f"error: {e}", file=sys.stderr)
        return NO_RUNNER
    except (ManifestError, client.ClientError, crypto.CryptoError, ResultsError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0
