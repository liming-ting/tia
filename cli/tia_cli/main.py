"""`tia` command line: baseline / select / explain / prune. See tia/README.md.

Exit codes: 0 = selection produced, 2 = run everything, 1 = error (callers must run everything).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import __version__
from . import engines as E
from . import prune as P

EXIT_OK, EXIT_ERROR, EXIT_RUN_ALL = 0, 1, 2


def _load_cli_config(path: str | None, root: str | None) -> dict:
    cand = path or (os.path.join(root, ".tia.json") if root else None)
    if cand and os.path.exists(cand):
        with open(cand, encoding="utf-8") as fh:
            return json.load(fh)
    if path:
        raise SystemExit("tia: config file not found: %s" % path)
    return {}


def _common(sp):
    sp.add_argument("--arena", "--repo", dest="arena", default=".", help="project checkout (default: current directory)")
    sp.add_argument("--engine", choices=["pytest", "vitest"], help="engine (default: detected from the project)")
    sp.add_argument("--config", help="engine configuration file (passed to the engine)")
    sp.add_argument("--store", help="baseline store directory (one recording per commit)")


def _select_args(sp):
    _common(sp)
    sp.add_argument("--baseline", help="use this baseline directory directly (instead of --store)")
    sp.add_argument("--base", help="compare with the merge base of HEAD and this ref (default: HEAD)")
    sp.add_argument("--durations", help="JSON with per-test-file durations, used only if the engine reports no time")
    sp.add_argument("--json", action="store_true", help="print the unified JSON result")
    sp.add_argument("--max-seconds", type=float, default=P.MAX_SECONDS, help="wall-clock limit for the whole selection")


def _prune_args(sp, flag: bool):
    if flag:
        sp.add_argument("--prune", action="store_true", help="let a model remove tests from large selections")
    sp.add_argument("--model", help="model name (default claude-opus-5-5)")
    sp.add_argument("--model-cmd", help="shell command that reads the prompt on stdin (default: claude -p ...)")
    sp.add_argument("--max-usd", type=float, default=None, help="spend limit for the selection (default 3)")
    sp.add_argument("--transcript", help="write the model transcript (JSON lines) to this file")
    sp.add_argument("--cli-config", help="front-end config JSON (keys: model, model_cmd, max_usd); default <repo>/.tia.json")


def build_parser():
    ap = argparse.ArgumentParser(prog="tia", description="test impact analysis for pytest and Vitest projects")
    ap.add_argument("--version", action="version", version="tia %s" % __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("baseline", help="one instrumented full run at the clean HEAD, stored per commit")
    _common(b)
    b.add_argument("--timeout", type=float, default=21600, help="kill the baseline after this many seconds (default 6 h)")
    b.add_argument("--json", action="store_true")
    s = sub.add_parser("select", help="tests to run for the change (working tree vs HEAD or vs --base)")
    _select_args(s)
    _prune_args(s, True)
    x = sub.add_parser("explain", help="which rule selected which tests, per changed file")
    _select_args(x)
    x.add_argument("--all", action="store_true", help="list every test (default: at most 10 per rule)")
    p = sub.add_parser("prune", help="apply the pruning step to a saved `tia select --json` result")
    p.add_argument("--from", dest="src", required=True, help="file with the unified JSON ('-' = stdin)")
    p.add_argument("--arena", "--repo", dest="arena", default=".")
    p.add_argument("--durations")
    p.add_argument("--json", action="store_true")
    p.add_argument("--elapsed", type=float, default=None, help="seconds already spent (default: the result's `seconds`)")
    p.add_argument("--max-seconds", type=float, default=P.MAX_SECONDS)
    _prune_args(p, False)
    return ap


def _exit_code(res: dict) -> int:
    if res.get("status") != "ok":
        return EXIT_ERROR
    return EXIT_RUN_ALL if res.get("run_all") else EXIT_OK


def _summary(res: dict) -> str:
    unit = "tests" if res.get("granularity") == "tests" else "test files"
    lines = []
    if res.get("status") != "ok":
        lines.append("tia: ERROR - run the whole suite. %s" % res.get("error", ""))
        return "\n".join(lines)
    if res.get("run_all"):
        lines.append("tia: run the WHOLE suite")
        for r in res.get("run_all_reasons") or []:
            lines.append("  because %s: %s%s" % (r.get("path") or "-", r.get("rule"), (" (%s)" % r["detail"]) if r.get("detail") else ""))
        return "\n".join(lines)
    sel = res.get("selected") or []
    t = res.get("time") or {}
    share = t.get("share")
    lines.append("tia: %d %s selected in %d files%s" % (
        len(sel), unit, len({E.file_of(s) for s in sel}),
        (", %.0f%% of the recorded test time" % (100 * share)) if isinstance(share, (int, float)) else ""))
    pr = res.get("pruning")
    if pr:
        if pr.get("called"):
            lines.append("  model pruning (%s): %s of %s candidates kept, %ss, $%s%s" % (
                pr.get("model"), pr.get("kept"), pr.get("candidates"), pr.get("seconds"), round(float(pr.get("cost_usd") or 0.0), 4),
                ("; answer not used: %s" % pr["fallback"]) if pr.get("fallback") else ""))
            if isinstance(pr.get("share_after"), (int, float)):
                lines.append("  after pruning: %.0f%% of the recorded test time" % (100 * pr["share_after"]))
        else:
            lines.append("  model pruning not used (%s)" % (pr.get("reason") or pr.get("fallback")))
    for c in res.get("changed") or []:
        lines.append("  changed %-8s %s" % (c.get("class"), c.get("path")))
    if not sel:
        lines.append("  no test can be affected by this change")
    return "\n".join(lines)


def _explain(res: dict, show_all: bool) -> str:
    out = [_summary(res), ""]
    if res.get("status") != "ok":
        return "\n".join(out)
    groups = res.get("groups") or []
    final = set(res.get("selected") or [])
    by_path: dict = {}
    for g in groups:
        by_path.setdefault(g.get("path"), []).append(g)
    changed = [c.get("path") for c in res.get("changed") or []]
    for path in changed + [p for p in by_path if p not in changed]:
        cls = next((c.get("class") for c in res.get("changed") or [] if c.get("path") == path), None)
        out.append("%s%s" % (path or "(several changed files)", (" [%s]" % cls) if cls else ""))
        gs = by_path.get(path, [])
        ra = [r for r in res.get("run_all_reasons") or [] if r.get("path") == path] if res.get("run_all") else []
        for r in ra:
            out.append("  run-all rule %s: %s" % (r.get("rule"), r.get("detail") or ""))
        if not gs and not ra:
            out.append("  selects nothing" + (" (%s)" % cls if cls in ("noop", "ignored") else ""))
        for g in gs:
            tests = g.get("tests") or []
            kept = [t for t in tests if t in final]
            head = "  %s / %s%s: %d tests" % (g.get("reason"), g.get("rule"), (" " + g["unit"]) if g.get("unit") else "",
                                              len(tests))
            if res.get("pruning", {}).get("called") and len(kept) != len(tests):
                head += " (%d kept after model pruning)" % len(kept)
            out.append(head)
            if g.get("detail"):
                out.append("    " + g["detail"][:500])
            for t in (tests if show_all else tests[:10]):
                out.append("    %s%s" % (t, "" if t in final or res.get("run_all") else "   [dropped by model]"))
            if not show_all and len(tests) > 10:
                out.append("    ... %d more (--all)" % (len(tests) - 10))
    return "\n".join(out)


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    E.install_signal_handlers()
    t0 = time.monotonic()
    try:
        arena = os.path.realpath(a.arena)
        root = E.repo_root(arena)
    except E.EngineError as ex:
        print(json.dumps({"schema_version": 2, "status": "error", "error": str(ex), "run_all": True, "selected": []}))
        return EXIT_ERROR

    if a.cmd == "prune":
        src = sys.stdin.read() if a.src == "-" else open(a.src, encoding="utf-8").read()
        res = json.loads(src)
        cfg = _load_cli_config(a.cli_config, root)
        durations = E.load_durations(a.durations) if a.durations else None
        if res.get("time") is None and durations is not None and res.get("status") == "ok":
            res["time"] = E.time_of(res, durations)
            res["time_source"] = "front-end durations file"
        elapsed = a.elapsed if a.elapsed is not None else float(res.get("seconds") or 0.0)
        res = P.prune(res, root, model=a.model or cfg.get("model") or P.DEFAULT_MODEL,
                      model_cmd=a.model_cmd or cfg.get("model_cmd"), durations=durations, elapsed=elapsed,
                      max_seconds=a.max_seconds, max_usd=a.max_usd or cfg.get("max_usd") or P.MAX_USD,
                      transcript=a.transcript)
        res["seconds"] = round(elapsed + res["pruning"].get("seconds", 0.0), 3)
        print(json.dumps(res, indent=1) if a.json else _summary(res))
        return _exit_code(res)

    try:
        engine = a.engine or E.detect_engine(root, a.config)
    except E.EngineError as ex:
        print(json.dumps({"schema_version": 2, "status": "error", "error": str(ex), "run_all": True, "selected": []}))
        return EXIT_ERROR
    config = os.path.abspath(a.config) if a.config else None

    if a.cmd == "baseline":
        if not a.store:
            print("tia: --store DIR is required", file=sys.stderr)
            return EXIT_ERROR
        try:
            info = E.baseline(engine, root, os.path.abspath(a.store), config, a.timeout)
        except E.EngineError as ex:
            info = {"status": "error", "engine": engine, "error": str(ex)}
        print(json.dumps(info, indent=1) if a.json else (
            "tia: baseline for %s stored in %s (%ss)" % (info.get("commit", "")[:12], info.get("store"), info.get("seconds"))
            if info["status"] == "ok" else "tia: baseline failed: %s" % info.get("error")))
        return EXIT_OK if info["status"] == "ok" else EXIT_ERROR

    if not a.store and not a.baseline:
        print("tia: --store DIR (or --baseline DIR) is required", file=sys.stderr)
        return EXIT_ERROR
    durations = E.load_durations(a.durations) if a.durations else None
    res = E.select(engine, root, os.path.abspath(a.store) if a.store else None,
                   os.path.abspath(a.baseline) if a.baseline else None, a.base, config,
                   timeout=max(10.0, a.max_seconds - 5), durations=durations)
    if a.cmd == "select" and a.prune:
        cfg = _load_cli_config(a.cli_config, root)
        res = P.prune(res, root, model=a.model or cfg.get("model") or P.DEFAULT_MODEL,
                      model_cmd=a.model_cmd or cfg.get("model_cmd"), durations=durations,
                      elapsed=time.monotonic() - t0, max_seconds=a.max_seconds,
                      max_usd=a.max_usd or cfg.get("max_usd") or P.MAX_USD, transcript=a.transcript)
    res["seconds"] = round(time.monotonic() - t0, 3)
    if a.cmd == "explain":
        print(json.dumps(res, indent=1) if a.json else _explain(res, a.all))
    else:
        print(json.dumps(res, indent=1) if a.json else _summary(res))
    return _exit_code(res)
