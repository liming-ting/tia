"""Command line: `tia-py baseline ...` and `tia-py select ...` (see README.md and tia/CONTRACT.md).

    tia-py baseline --arena DIR (--store DIR | --out DIR) [--config FILE]
    tia-py select   --arena DIR (--store DIR [--base REF] | --baseline DIR) [--config FILE] [--json]

`--store` keeps one recording per commit under <store>/<commit sha>/ (contract); `--out`/`--baseline` name one
recording directory directly (Phase 1 interface, still supported).
Exit codes: 0 = result printed (status ok), 2 = status error (the caller runs everything), 1 = usage error.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

TIA_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _reexec(py):
    """Run the tool under the project's interpreter, so its parser accepts the project's syntax."""
    if os.environ.get("TIA_PY_NO_REEXEC") or not py or not os.path.exists(py):
        return
    if os.path.realpath(py) == os.path.realpath(sys.executable):
        return
    env = dict(os.environ)
    env["TIA_PY_NO_REEXEC"] = "1"
    script = os.path.join(TIA_DIR, "tia-py")
    os.execve(py, [py, "-I", "-S", script] + sys.argv[1:], env)


def _git(arena, *args):
    p = subprocess.run(["git", "-C", arena, *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("git %s: %s" % (" ".join(args), p.stderr.strip()))
    return p.stdout.strip()


def _error(msg, t0, ref=None):
    return {"schema_version": 2, "engine": "pytest", "status": "error", "error": msg,
            "base": {"commit": None, "ref": ref}, "granularity": "tests", "run_all": True,
            "run_all_reasons": [{"path": None, "rule": "error", "detail": msg[:300]}],
            "selected": [], "groups": [], "time": None, "changed": [], "seconds": round(time.monotonic() - t0, 3)}


def _newest_recording(store, exclude=None):
    best = None
    try:
        names = sorted(os.listdir(store))
    except OSError:
        return None
    for n in names:
        d = os.path.join(store, n)
        if n == exclude or n.startswith(".") or not os.path.exists(os.path.join(d, "baseline.pkl")):
            continue
        m = os.path.getmtime(os.path.join(d, "baseline.pkl"))
        if best is None or (m, n) > best[0]:
            best = ((m, n), d)
    return best[1] if best else None


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tia-py", description="pytest test selection from a baseline recording")
    sp = ap.add_subparsers(dest="cmd", required=True)
    b = sp.add_parser("baseline", help="instrumented full run at the clean HEAD")
    b.add_argument("--arena", required=True, help="project checkout (git work tree) at a clean commit")
    g = b.add_mutually_exclusive_group(required=True)
    g.add_argument("--store", help="baseline store: the recording goes to <store>/<HEAD sha>/")
    g.add_argument("--out", help="directory for the recording (Phase 1 interface)")
    b.add_argument("--config", default=None, help="per-project JSON config (optional)")
    s = sp.add_parser("select", help="tests to run for the change between the base commit and the working tree")
    s.add_argument("--arena", required=True)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--store", help="baseline store (recordings keyed by commit)")
    g.add_argument("--baseline", help="one recording directory (Phase 1 interface; base = HEAD)")
    s.add_argument("--base", default=None, help="base = git merge-base HEAD REF (default: HEAD)")
    s.add_argument("--config", default=None, help="config: interpreter and extra ignore/docs/run_all patterns")
    s.add_argument("--json", action="store_true", help="print the JSON result (default)")
    s.add_argument("--max-seconds", type=float, default=None,
                   help="time limit of the selection; when reached the result is run_all with rule time-limit "
                        "(default: select_max_seconds of the config, 0 = none)")
    a = ap.parse_args(argv)
    from . import config as C
    arena = os.path.realpath(a.arena)
    if a.cmd == "baseline":
        cfg = C.load(a.config)
        _reexec(C.arena_python(arena, cfg))
        from . import baseline
        log = lambda m: print(m, file=sys.stderr, flush=True)  # noqa: E731
        if a.store:
            head = _git(arena, "rev-parse", "HEAD")
            os.makedirs(a.store, exist_ok=True)
            tmp = os.path.join(a.store, ".tmp-%s-%d" % (head, os.getpid()))
            shutil.rmtree(tmp, ignore_errors=True)
            try:
                meta = baseline.build(arena, tmp, a.config, log=log)
            except BaseException:
                shutil.rmtree(tmp, ignore_errors=True)
                raise
            final = os.path.join(a.store, head)
            if os.path.exists(final):
                old = final + ".old-%d" % os.getpid()
                os.replace(final, old)
                os.replace(tmp, final)
                shutil.rmtree(old, ignore_errors=True)
            else:
                os.replace(tmp, final)
            out = final
        else:
            meta = baseline.build(arena, a.out, a.config, log=log)
            out = a.out
        print(json.dumps({"status": "ok", "baseline": os.path.abspath(out), "commit": meta["head"],
                          "tests": meta["n_tests"], "run_seconds": meta["run_seconds"],
                          "process_seconds": meta["process_seconds"], "cold": meta.get("cold")}))
        return 0

    t0 = time.monotonic()
    from . import select as S
    ref = a.base
    try:
        overrides = C.load(a.config) if a.config else None
        if a.store:
            base = _git(arena, "merge-base", "HEAD", ref) if ref else _git(arena, "rev-parse", "HEAD")
            bdir = os.path.join(a.store, base)
            if not os.path.exists(os.path.join(bdir, "baseline.pkl")):
                res = S.no_baseline(arena, base, ref, _newest_recording(a.store, exclude=base),
                                    "no recording for base commit %s in the store" % base[:12])
                res["seconds"] = round(time.monotonic() - t0, 3)
                print(S.dumps(res))
                return 0
        else:
            bdir = a.baseline
            base = _git(arena, "merge-base", "HEAD", ref) if ref else None
        try:
            with open(os.path.join(bdir, "meta.json")) as fh:
                meta = json.load(fh)
            py = C.arena_python(arena, overrides) if overrides else C.arena_python(arena, meta["config"])
            _reexec(py)
        except (OSError, ValueError, KeyError):
            pass
        try:
            lim = a.max_seconds
            if lim is not None:
                lim = max(1e-6, lim - (time.monotonic() - t0)) if lim > 0 else 0
            res = S.select(arena, bdir, base=base, ref=ref, overrides=overrides, max_seconds=lim)
        except RuntimeError as ex:
            if "baseline format" in str(ex) and a.store:
                res = S.no_baseline(arena, base, ref, bdir, str(ex))
            else:
                raise
    except Exception as ex:
        res = _error("%s: %s" % (type(ex).__name__, ex), t0, ref)
        print(S.dumps(res))
        return 2
    res["seconds"] = round(time.monotonic() - t0, 3)
    print(S.dumps(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
