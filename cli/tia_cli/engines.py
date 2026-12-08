"""Engine discovery and invocation, plus the adapter from Phase 1 engine output to the unified
schema of tia/CONTRACT.md (schema_version 2).

The engines are found relative to this file (tia/py/tia-py, tia/vitest/bin/tia-vitest.mjs) unless
TIA_PY_ENGINE / TIA_VITEST_ENGINE name another executable.
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TIA_ROOT = os.path.dirname(os.path.dirname(HERE))          # .../tia
ENGINE_FILES = {
    "pytest": os.path.join(TIA_ROOT, "py", "tia-py"),
    "vitest": os.path.join(TIA_ROOT, "vitest", "bin", "tia-vitest.mjs"),
}
GRANULARITY = {"pytest": "tests", "vitest": "files"}
# Phase 1 safety rules that force "run everything" (used to fill run_all_reasons when the engine does not)
RUN_ALL_RULES = {"global-config", "environment", "unknown-file", "no-baseline", "base-unsupported"}

VITEST_CONFIGS = ("vitest.config.*", "vite.config.*", "vitest.workspace.*", "vitest.projects.*")
PYTEST_MARKERS = ("pytest.ini", "conftest.py", "tox.ini", "setup.cfg", "pyproject.toml", "setup.py")


class EngineError(Exception):
    pass


def git(arena: str, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", *args], cwd=arena, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise EngineError("git %s failed: %s" % (" ".join(args), p.stderr.strip()[:500]))
    return p.stdout.strip()


def repo_root(path: str) -> str:
    return git(path, "rev-parse", "--show-toplevel")


def engine_cmd(engine: str) -> list[str]:
    override = os.environ.get("TIA_PY_ENGINE" if engine == "pytest" else "TIA_VITEST_ENGINE")
    path = override or ENGINE_FILES[engine]
    if path.endswith((".mjs", ".js")):
        return ["node", path]
    if path.endswith("tia-py") or path.endswith(".py"):
        return [sys.executable, path]
    return [path]


def _package_json_mentions_vitest(root: str) -> bool:
    for pj in [os.path.join(root, "package.json")] + glob.glob(os.path.join(root, "*", "*", "package.json"))[:200] \
            + glob.glob(os.path.join(root, "*", "package.json"))[:200]:
        if "node_modules" in pj:
            continue
        try:
            with open(pj, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        blob = json.dumps({k: d.get(k) for k in ("scripts", "devDependencies", "dependencies")})
        if "vitest" in blob:
            return True
    return False


def detect_engine(root: str, config: str | None = None) -> str:
    """pytest or vitest, from the project files (and the engine config's keys, if given)."""
    if config:
        try:
            with open(config, encoding="utf-8") as fh:
                keys = set(json.load(fh))
        except (OSError, ValueError):
            keys = set()
        if keys & {"vitest_bin", "vitest_args", "baseline_timeout_s", "cwd"}:
            return "vitest"
        if keys & {"pytest_args", "python", "xdist"}:
            return "pytest"
    has_vitest = any(glob.glob(os.path.join(root, pat)) or glob.glob(os.path.join(root, "packages", "*", pat))
                     for pat in VITEST_CONFIGS) or _package_json_mentions_vitest(root)
    has_pytest = any(os.path.exists(os.path.join(root, m)) for m in PYTEST_MARKERS)
    if has_vitest != has_pytest:
        return "vitest" if has_vitest else "pytest"
    if has_vitest and has_pytest:
        strong_py = any(os.path.exists(os.path.join(root, m)) for m in ("pytest.ini", "conftest.py"))
        if strong_py:
            raise EngineError("both pytest and Vitest markers found; pass --engine pytest|vitest")
        return "vitest"
    raise EngineError("cannot tell whether this is a pytest or a Vitest project; pass --engine pytest|vitest")


_NATIVE: dict[str, bool] = {}
_CHILDREN: set[int] = set()   # process groups of running engine/model commands (started in their own session)


def install_signal_handlers() -> None:
    """On SIGTERM/SIGINT/SIGHUP kill the engine or model process groups we started, then exit (128 + signal).
    Without this, `timeout tia ...` would kill only the front end and leave the engine running."""
    import signal

    def handler(signum, _frame):
        for pgid in list(_CHILDREN):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        os._exit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


_HELP: dict[str, str] = {}


def _select_help(engine: str) -> str:
    if engine not in _HELP:
        try:
            p = subprocess.run(engine_cmd(engine) + ["select", "--help"], capture_output=True, text=True, timeout=60)
            _HELP[engine] = p.stdout + p.stderr
        except (OSError, subprocess.TimeoutExpired):
            _HELP[engine] = ""
    return _HELP[engine]


def supports_store(engine: str) -> bool:
    """True when the engine implements the Phase 2 contract flags (--store/--base) itself."""
    if engine not in _NATIVE:
        _NATIVE[engine] = "--store" in _select_help(engine)
    return _NATIVE[engine]


def supports_max_seconds(engine: str) -> bool:
    """True when the engine's select takes --max-seconds (it then answers run_all/time-limit itself in time)."""
    return "--max-seconds" in _select_help(engine)


def run_engine(engine: str, args: list[str], cwd: str, timeout: float, env: dict | None = None):
    """Returns (returncode, stdout, stderr, seconds, timed_out).

    stdout and stderr go to temporary files, not pipes: Node writes to a pipe asynchronously, and an engine that
    ends with process.exit() loses everything past the first 64 KiB (seen with tia-vitest on large selections)."""
    import tempfile
    t0 = time.monotonic()
    with tempfile.TemporaryFile("w+") as fo, tempfile.TemporaryFile("w+") as fe:
        p = subprocess.Popen(engine_cmd(engine) + args, cwd=cwd, stdout=fo, stderr=fe,
                             text=True, env=env, start_new_session=True)
        _CHILDREN.add(p.pid)
        timed_out = False
        try:
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            import signal
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            timed_out = True
        finally:
            _CHILDREN.discard(p.pid)
        fo.seek(0)
        fe.seek(0)
        return p.returncode, fo.read(), fe.read(), time.monotonic() - t0, timed_out


def last_json(text: str):
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------- baseline

def baseline(engine: str, arena: str, store: str, config: str | None, timeout: float) -> dict:
    if supports_store(engine):
        args = ["baseline", "--arena", arena, "--store", store] + (["--config", config] if config else [])
        out_dir = None
    else:
        if git(arena, "status", "--porcelain", "--untracked-files=no"):
            raise EngineError("the checkout has uncommitted changes; build the baseline at a clean commit")
        sha = git(arena, "rev-parse", "HEAD")
        out_dir = os.path.join(store, sha)
        os.makedirs(store, exist_ok=True)
        args = ["baseline", "--arena", arena, "--out", out_dir] + (["--config", config] if config else [])
    rc, out, err, secs, to = run_engine(engine, args, arena, timeout)
    if to or rc != 0:
        raise EngineError("baseline %s (exit %s): %s" % ("timed out" if to else "failed", rc, (err or out)[-2000:]))
    if engine == "vitest" and err and err.strip():
        # the Vitest engine prints warnings that change later selections (test files that failed during the
        # baseline run, programs started by the main process, ...) on stderr: show them
        sys.stderr.write(err if err.endswith("\n") else err + "\n")
    res = last_json(out) or {}
    return {"status": "ok", "engine": engine, "store": os.path.abspath(store),
            "commit": git(arena, "rev-parse", "HEAD"), "baseline_dir": out_dir, "seconds": round(secs, 2),
            "engine_output": res}


# ---------------------------------------------------------------- select

def _error(engine: str, msg: str, base: dict) -> dict:
    return {"schema_version": 2, "engine": engine, "status": "error", "error": msg, "base": base,
            "granularity": GRANULARITY.get(engine, "files"), "run_all": True,
            "run_all_reasons": [{"path": None, "rule": "error", "detail": msg[:300]}],
            "selected": [], "groups": [], "time": None, "changed": []}


def _run_all(engine: str, rule: str, detail: str, base: dict) -> dict:
    return {"schema_version": 2, "engine": engine, "status": "ok", "base": base,
            "granularity": GRANULARITY.get(engine, "files"), "run_all": True,
            "run_all_reasons": [{"path": None, "rule": rule, "detail": detail}], "selected": [], "groups": [],
            "time": {"selected_s": None, "total_s": None, "share": 1.0}, "changed": [],
            "precise": [], "safety": [], "safety_reasons": [{"path": None, "rule": rule, "detail": detail, "added": 0}]}


def select(engine: str, arena: str, store: str | None, baseline_dir: str | None, base_ref: str | None,
           config: str | None, timeout: float, durations: dict | None = None, env: dict | None = None) -> dict:
    """Run the engine's select and return the unified (schema 2) result. Never raises for engine failures."""
    t0 = time.monotonic()
    head = git(arena, "rev-parse", "HEAD")
    try:
        base_commit = git(arena, "merge-base", "HEAD", base_ref) if base_ref else head
    except EngineError as ex:
        return _error(engine, str(ex), {"commit": None, "ref": base_ref})
    base = {"commit": base_commit, "ref": base_ref}
    if store and supports_store(engine):
        args = ["select", "--arena", arena, "--store", store, "--json"] + (["--base", base_ref] if base_ref else []) \
            + (["--config", config] if config else [])
    else:
        if baseline_dir is None:
            if store is None:
                return _error(engine, "either --store or --baseline is required", base)
            baseline_dir = os.path.join(store, base_commit)
            if not os.path.isdir(baseline_dir):
                return _finish(_run_all(engine, "no-baseline", "no recording for %s in %s" % (base_commit[:12], store),
                                        base), durations, t0)
        if base_commit != head:
            # Phase 1 engines compare the working tree with HEAD only; a merge base further back cannot be
            # analysed without changing the checkout, so run everything (safe).
            return _finish(_run_all(engine, "base-unsupported",
                                    "engine compares with HEAD only; merge base %s is not HEAD" % base_commit[:12],
                                    base), durations, t0)
        args = ["select", "--arena", arena, "--baseline", baseline_dir, "--json"]
    if supports_max_seconds(engine):
        # the engine stops itself a little before the front end's limit and answers run_all (rule time-limit)
        args += ["--max-seconds", "%.1f" % max(1.0, timeout - (time.monotonic() - t0) - 10.0)]
    rc, out, err, secs, to = run_engine(engine, args, arena, timeout, env=env)
    if to:
        return _error(engine, "engine select timed out after %.0fs" % secs, base)
    raw = last_json(out)
    if not isinstance(raw, dict):
        return _error(engine, "engine exit %s, unparseable output: %s" % (rc, (err or out)[-1500:]), base)
    if raw.get("status") != "ok":
        res = _error(engine, "engine error: %s" % (raw.get("error") or err[-1500:]), base)
        res["engine_output"] = raw
        return res
    return _finish(unify(raw, engine, base), durations, t0)


def _finish(res: dict, durations: dict | None, t0: float) -> dict:
    if res.get("time") is None and durations is not None:
        res["time"] = time_of(res, durations)
        res["time_source"] = "front-end durations file"
    elif res.get("time") is not None:
        res.setdefault("time_source", "engine")
    res["seconds"] = round(time.monotonic() - t0, 3)
    return res


def unify(raw: dict, engine: str, base: dict) -> dict:
    """Fill the schema-2 fields the engine did not provide (Phase 1 output: precise/safety/safety_reasons)."""
    res = dict(raw)
    res.setdefault("schema_version", 2)
    res.setdefault("engine", engine)
    res.setdefault("base", base)
    res.setdefault("granularity", GRANULARITY[engine])
    res["selected"] = sorted(set(res.get("selected") or []))
    if "run_all_reasons" not in res:
        reasons = [{"path": r.get("path"), "rule": r.get("rule"), "detail": r.get("detail", "")}
                   for r in res.get("safety_reasons") or [] if r.get("rule") in RUN_ALL_RULES]
        if res.get("run_all") and not reasons:
            reasons = [{"path": r.get("path"), "rule": r.get("rule"), "detail": r.get("detail", "")}
                       for r in res.get("safety_reasons") or []] or [{"path": None, "rule": "unspecified", "detail": ""}]
        res["run_all_reasons"] = reasons if res.get("run_all") else []
    if "groups" not in res:
        res["groups"] = synth_groups(res)
        res["groups_synthesized"] = True
    res.setdefault("time", None)
    return res


def synth_groups(res: dict) -> list[dict]:
    """Groups for Phase 1 output, which does not attribute tests to changed files."""
    precise = set(res.get("precise") or [])
    safety = set(res.get("safety") or []) - precise
    extra = set(res.get("selected") or []) - precise - safety
    effective = [c for c in res.get("changed") or [] if c.get("class") not in ("noop", "ignored")]
    non_test = [c for c in effective if c.get("class") != "test"]
    groups = []
    if precise:
        one = non_test[0] if len(non_test) == 1 else None
        groups.append({"reason": "evidence", "rule": "recorded", "path": one["path"] if one else None,
                       "path_class": one.get("class") if one else None, "unit": "",
                       "detail": "the baseline recording shows these tests executed (or read) the changed code/files"
                                 + ("" if one else "; changed: " + ", ".join(c["path"] for c in effective[:20])),
                       "tests": sorted(precise)})
    if safety:
        reasons = res.get("safety_reasons") or []
        groups.append({"reason": "safety", "rule": "+".join(sorted({r.get("rule", "?") for r in reasons})) or "safety",
                       "path": reasons[0].get("path") if len({r.get("path") for r in reasons}) == 1 else None,
                       "unit": "",
                       "detail": "; ".join("%s: %s%s" % (r.get("path"), r.get("rule"),
                                                          (" (%s)" % r["detail"]) if r.get("detail") else "")
                                           for r in reasons[:30]),
                       "tests": sorted(safety)})
    if extra:
        groups.append({"reason": "evidence", "rule": "changed-test-file", "path": None, "unit": "",
                       "detail": "whole test files whose set of tests may have changed", "tests": sorted(extra)})
    return groups


# ---------------------------------------------------------------- durations / time share

def load_durations(path: str) -> dict:
    """{test file: {"duration_s": float, "n_tests": int}}; accepts a bare mapping or a JSON with `file_stats`."""
    with open(path, encoding="utf-8") as fh:
        d = json.load(fh)
    return {norm(k): v for k, v in (d.get("file_stats", d) if isinstance(d, dict) else {}).items()}


def norm(p: str) -> str:
    p = str(p).replace("\\", "/")
    return p[2:] if p.startswith("./") else p


def file_of(entry: str) -> str:
    return norm(entry.split("::", 1)[0])


def share_of(entries, durations: dict, tests: bool) -> tuple[float, float]:
    total = sum(s.get("duration_s", 0.0) for s in durations.values())
    if not tests:
        sel = sum(durations.get(norm(e), {}).get("duration_s", 0.0) for e in set(entries))
    else:
        per: dict[str, int] = {}
        whole: set[str] = set()
        for e in set(entries):
            if "::" in e:
                per[file_of(e)] = per.get(file_of(e), 0) + 1
            else:
                whole.add(norm(e))
        sel = 0.0
        for f in whole:
            sel += durations.get(f, {}).get("duration_s", 0.0)
        for f, k in per.items():
            if f in whole:
                continue
            s = durations.get(f)
            if s and s.get("n_tests"):
                sel += s.get("duration_s", 0.0) * min(1.0, k / s["n_tests"])
    return sel, total


def time_of(res: dict, durations: dict) -> dict:
    total = sum(s.get("duration_s", 0.0) for s in durations.values())
    if res.get("run_all"):
        return {"selected_s": round(total, 3), "total_s": round(total, 3), "share": 1.0}
    sel, total = share_of(res.get("selected") or [], durations, res.get("granularity") == "tests")
    return {"selected_s": round(sel, 3), "total_s": round(total, 3), "share": round(sel / total, 4) if total else None}
