"""`baseline`: one instrumented full pytest run at the clean base state + the static picture of every module."""
import glob
import hashlib
import json
import os
import pickle
import shutil
import subprocess
import sys
import time

from . import config as C
from . import static

TIA_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FORMAT = 5


RECORDING_FILES = ("__init__.py", "baseline.py", "config.py", "plugin.py", "static.py")


def tool_digest():
    """Digest of the files that determine a recording (select.py and cli.py do not)."""
    h = hashlib.sha256()
    d = os.path.dirname(os.path.abspath(__file__))
    for f in sorted(os.listdir(d)):
        if f in RECORDING_FILES:
            with open(os.path.join(d, f), "rb") as fh:
                h.update(f.encode() + b"\0" + fh.read())
    return h.hexdigest()[:16]


def git(arena, *args, check=True):
    p = subprocess.run(["git", "-C", arena, *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise SystemExit("git %s failed: %s" % (" ".join(args), p.stderr.strip()))
    return p.stdout


def dirty_paths(arena):
    out = git(arena, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    paths = []
    for rec in out.split("\0"):
        if len(rec) > 3:
            paths.append(rec[3:])
    return sorted(paths)


def site_dirs(py):
    code = ("import json, site, sysconfig; p = sysconfig.get_paths(); "
            "print(json.dumps(sorted({p['purelib'], p['platlib']})))")
    p = subprocess.run([py, "-c", code], capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit("cannot run the project interpreter %s: %s" % (py, p.stderr.strip()[-500:]))
    return json.loads(p.stdout)


def check_versions(py):
    """Supported: Python >= 3.10 and pytest >= 8 in the project environment; anything else is refused clearly."""
    code = ("import sys, json\ntry:\n import pytest; v = pytest.__version__\nexcept Exception as e:\n v = None\n"
            "print(json.dumps([list(sys.version_info[:2]), v]))")
    p = subprocess.run([py, "-c", code], capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit("cannot run the project interpreter %s: %s" % (py, p.stderr.strip()[-500:]))
    (major, minor), pv = json.loads(p.stdout.strip().splitlines()[-1])
    if (major, minor) < (3, 10):
        raise SystemExit("unsupported: Python %d.%d in the project environment (tia-py needs Python >= 3.10)" % (
            major, minor))
    if not pv:
        raise SystemExit("unsupported: pytest is not installed in the project environment %s" % py)
    try:
        pmaj = int(pv.split(".")[0])
    except ValueError:
        pmaj = 0
    if pmaj < 8:
        raise SystemExit("unsupported: pytest %s (tia-py needs pytest >= 8)" % pv)
    return pv


def env_digest(dirs):
    """Installed distributions (dist-info/egg-info names = name + version) and .pth files, per site directory."""
    h = hashlib.sha256()
    items = []
    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            if n.endswith((".dist-info", ".egg-info", ".egg-link")):
                items.append(n)
            elif n.endswith(".pth"):
                try:
                    with open(os.path.join(d, n), "rb") as fh:
                        items.append(n + ":" + hashlib.sha256(fh.read()).hexdigest()[:16])
                except OSError:
                    items.append(n)
    for it in items:
        h.update(it.encode() + b"\n")
    return h.hexdigest(), items


def _kill_group(pgid):
    import signal
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def run_pytest(cmd, cwd, env, logfile, timeout):
    """Run pytest in its own process group. When it ends (or times out, or this process is told to stop) the whole
    group is killed: the cold-pass processes it forked and anything the tests started and left running (pool
    workers, servers), so the baseline always terminates and leaves nothing behind."""
    import signal
    with open(logfile, "w") as lf:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True)
        old = {}

        def stop(signum, frame):
            _kill_group(p.pid)
            raise SystemExit("baseline interrupted by signal %d" % signum)

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                old[sig] = signal.signal(sig, stop)
            except (ValueError, OSError):
                pass
        try:
            try:
                rc = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_group(p.pid)
                p.wait()
                raise SystemExit("baseline run exceeded %s s" % timeout)
            _kill_group(p.pid)   # leftovers of the test run
            return rc
        finally:
            for sig, h in old.items():
                try:
                    signal.signal(sig, h)
                except (ValueError, OSError):
                    pass


def module_names(files, loaded):
    """Map repository .py files to module names. Roots are inferred from the modules actually imported in the
    baseline run (name <-> file); other files take the most specific matching root."""
    roots = {}
    for name, rp in loaded.items():
        stem = rp[:-len("/__init__.py")] if rp.endswith("/__init__.py") else rp[:-3]
        if rp == "__init__.py":
            continue
        parts = stem.split("/")
        nparts = name.split(".")
        if len(nparts) <= len(parts) and parts[len(parts) - len(nparts):] == nparts:
            root = "/".join(parts[:len(parts) - len(nparts)])
            roots[root] = roots.get(root, 0) + 1
    rootlist = sorted(roots, key=lambda r: (-len(r), r))
    by_file = {rp: name for name, rp in loaded.items()}
    out = {}
    for rp in files:
        if rp in by_file:
            # several names can map to one file (aliases); keep the shortest, then lexicographic
            cands = sorted((n for n, f in loaded.items() if f == rp), key=lambda n: (len(n), n))
            out[rp] = cands[0]
            continue
        stem = rp[:-len("/__init__.py")] if rp.endswith("/__init__.py") else rp[:-3]
        chosen = None
        for r in rootlist:
            if r == "" or stem == r or stem.startswith(r + "/"):
                rest = stem[len(r) + 1:] if r else stem
                if rest and all(p.isidentifier() for p in rest.split("/")):
                    chosen = rest.replace("/", ".")
                    break
        if chosen is None:
            chosen = stem.replace("/", ".")
        out[rp] = chosen
    return out, rootlist


def merge_raw(raw_dir):
    files = sorted(glob.glob(os.path.join(raw_dir, "raw-*.json")))
    if not files:
        raise SystemExit("the baseline run wrote no data (is the plugin loaded? see pytest.log)")
    parts = []
    for f in files:
        with open(f) as fh:
            parts.append(json.load(fh))
    return parts


CODE_PSEUDO = ("<lambda>", "<genexpr>", "<listcomp>", "<setcomp>", "<dictcomp>", "<module>")


def map_code_to_block(rp, line, qual, summ):
    """Runtime code object -> block id of the static picture ('<load>' = load-level code of the module)."""
    if summ is None:
        return "<load>"
    parts = qual.split(".")
    # strip pseudo scopes (lambdas, comprehensions) to the enclosing real scope
    while parts and parts[-1] in CODE_PSEUDO:
        parts.pop()
        if parts and parts[-1] == "<locals>":
            parts.pop()
    if not parts:
        return "<load>"
    qn = ".".join(parts)
    blocks = summ["_blocks_by_q"].get(qn)
    if blocks:
        exact = [b for b in blocks if b[1] == line]
        if exact:
            return "%s@%d" % (qn, exact[0][1])
        inside = [b for b in blocks if b[1] <= line <= b[3]]
        if inside:
            return "%s@%d" % (qn, inside[0][1])
        if len(blocks) == 1:
            return "%s@%d" % (qn, blocks[0][1])
    if qn in summ["_classes"]:
        # class body: load level, unless the class is local to a function
        if "<locals>" in parts:
            k = len(parts) - 1 - parts[::-1].index("<locals>")
            return map_code_to_block(rp, line, ".".join(parts[:k]), summ)
        return "<load>"
    # unknown: innermost block containing the line
    best = None
    for b in summ["blocks"]:
        if b[1] <= line <= b[3] and (best is None or b[1] >= best[1]):
            best = b
    if best is not None:
        return "%s@%d" % (best[0], best[1])
    return "<load>"


def build(arena, out, cfg_path=None, log=print):
    arena = os.path.realpath(arena)
    out = os.path.abspath(out)   # tests may change the working directory
    cfg = C.load(cfg_path)
    py = C.arena_python(arena, cfg)
    if not os.path.exists(py):
        raise SystemExit("project interpreter not found: %s (set `python` in the config)" % py)
    dirty = dirty_paths(arena)
    if dirty:
        raise SystemExit("the arena is not clean (baseline must be built at the clean base): %s" % dirty[:10])
    head = git(arena, "rev-parse", "HEAD").strip()
    os.makedirs(out, exist_ok=True)
    raw = os.path.join(out, "raw")
    shutil.rmtree(raw, ignore_errors=True)
    os.makedirs(raw)
    check_versions(py)
    sdirs = site_dirs(py)
    edig, eitems = env_digest(sdirs)

    dists = {n.split("-")[0].lower().replace("_", "-") for n in eitems if n.endswith((".dist-info", ".egg-info"))}
    cmd = [py, "-m", "pytest", *cfg["pytest_args"], "-p", "tia_py.plugin"]
    if "pytest-randomly" in dists:
        cmd += ["-p", "no:randomly"]   # a fixed test order keeps independently built baselines identical
    if cfg["xdist"]:
        cmd += ["-n", str(cfg["xdist"])]
    elif "pytest-xdist" in dists:
        cmd += ["-n", "0"]            # serial even if the project's addopts ask for workers
    env = dict(os.environ)
    env.update({k: str(v) for k, v in cfg["env"].items()})
    env["PYTHONPATH"] = TIA_DIR + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["TIA_PY_OUT"] = raw
    if "XDG_CACHE_HOME" not in cfg["env"]:
        # on-disk user caches (platformdirs/XDG) persist between runs and would make what a test executes depend on
        # earlier runs; every baseline (and every cold-pass process, see plugin.py) starts with an empty one, as a
        # fresh CI job does
        env["XDG_CACHE_HOME"] = os.path.join(raw, "xdg-cache")
        env["TIA_PY_FRESH_CACHE"] = "1"
    env["TIA_PY_ROOT"] = arena
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    cold = bool(cfg.get("cold_pass", True))
    cold_workers = int(cfg.get("cold_workers", 0) or 0) or max(1, min(4, os.cpu_count() or 1))
    # cold_orders 0 = automatic: 1 (reverse order) for a serial main pass; 2 under xdist. Cross-test state is found
    # where runs disagree about who executed a block; a serial main pass runs each file in file order, the opposite
    # of the reverse cold run, but under xdist a file's tests are spread over workers in no fixed order and can
    # agree with the reverse run by chance, so the forward cold run supplies the opposite order (self-test "cache
    # filled by an earlier test" under xdist)
    co = int(cfg.get("cold_orders") or 0) or (2 if cfg["xdist"] else 1)
    env["TIA_PY_COLD_ORDERS"] = "2" if co >= 2 else "1"
    if cold and not cfg["xdist"]:
        env["TIA_PY_COLD"] = str(cold_workers)
    log("baseline: %s" % " ".join(cmd))
    t0 = time.monotonic()
    rc = run_pytest(cmd, arena, env, os.path.join(out, "pytest.log"), cfg["timeout"])
    if rc not in (0, 1):
        raise SystemExit("baseline pytest run failed with exit code %s (see %s)" % (rc, os.path.join(out, "pytest.log")))
    if cold and cfg["xdist"]:
        # under pytest-xdist the cold pass runs in a separate serial invocation that only collects and forks
        cmd2 = [c for c in cmd]
        i = cmd2.index("-n")
        cmd2[i + 1] = "0"
        env2 = dict(env)
        env2["TIA_PY_COLD"] = str(cold_workers)
        env2["TIA_PY_COLD_ONLY"] = "1"
        if "PYTEST_XDIST_WORKER_COUNT" not in cfg["env"]:
            # the cold runs go `cold_workers` at a time, like xdist workers: projects that size their thread pools
            # (BLAS/OpenMP) from pytest-xdist's worker count at start-up then do so here as in the main pass,
            # instead of every cold run using all CPUs (oversubscription made the cold pass several times slower)
            env2["PYTEST_XDIST_WORKER_COUNT"] = str(cold_workers)
        left = max(60, cfg["timeout"] - (time.monotonic() - t0))
        rc2 = run_pytest(cmd2, arena, env2, os.path.join(out, "pytest-cold.log"), left)
        if rc2 not in (0, 1, 5):
            log("baseline: WARNING cold-pass invocation exited with %s" % rc2)
    run_secs = time.monotonic() - t0
    t1 = time.monotonic()
    after = dirty_paths(arena)
    parts = merge_raw(raw)
    data = assemble(arena, parts, log, read_cold_summary(raw))
    data["meta"] = {
        "format": FORMAT, "tool": tool_digest(), "head": head, "arena": arena, "python": py,
        "site_dirs": sdirs, "env_digest": edig, "env_items": eitems, "config": cfg,
        "pytest_cmd": cmd, "pytest_rc": rc, "run_seconds": round(run_secs, 2),
        "dirty_after_run": after, "workers": sorted({p["worker"] for p in parts}),
        "recorder": sorted({p["mode"] for p in parts}),
    }
    data["meta"]["process_seconds"] = round(time.monotonic() - t1, 2)
    with open(os.path.join(out, "baseline.pkl"), "wb") as fh:
        pickle.dump(data, fh, protocol=4)
    meta = dict(data["meta"])
    meta.pop("env_items")
    meta["n_tests"] = len(data["tests"])
    cs = dict(data.get("cold") or {})
    cs["missing"] = len(cs.get("missing") or ())
    cs["order_dependent_tests"] = len(data.get("order_dep") or ())
    meta["cold"] = cs
    meta["pytest_version"] = data.get("pytest_version")
    meta["n_blocks_with_evidence"] = len(data["evidence"])
    meta["n_modules"] = len(data["summ"])
    meta["outcomes"] = {}
    for t in data["tests"]:
        o = data["outcome"].get(t) or "none"
        meta["outcomes"][o] = meta["outcomes"].get(o, 0) + 1
    with open(os.path.join(out, "meta.json"), "w") as fh:
        json.dump(meta, fh, indent=1, sort_keys=True)
    shutil.rmtree(raw, ignore_errors=True)
    log("baseline: %d tests, run %.1fs, processing %.1fs, rc=%s" % (len(data["tests"]), run_secs,
                                                                    meta["process_seconds"], rc))
    if after:
        log("baseline: WARNING the test run left changes in the arena: %s" % after[:10])
    return meta


def _dedup(xs):
    seen, out = set(), []
    for x in xs:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def read_cold_summary(raw_dir):
    try:
        with open(os.path.join(raw_dir, "cold-summary.json")) as fh:
            return json.load(fh).get("files", {})
    except (OSError, ValueError):
        return None


def assemble(arena, parts_all, log, cold_summary=None):
    parts = [p for p in parts_all if p.get("pass", "main") == "main"]
    cold_parts = [p for p in parts_all if p.get("pass") == "cold"]
    if not parts:
        raise SystemExit("the baseline run wrote no main recording (see pytest.log)")
    for p in cold_parts:
        # session-level contexts of a cold child repeat the main run's; only per-test/per-file evidence counts
        for key in ("contexts", "opens", "lists", "spawns"):
            for c in ("s:", "e:"):
                p.get(key, {}).pop(c, None)
    # ---- tests
    tests, tfile, dur, outcome = [], {}, {}, {}
    order = []
    for p in parts:
        order += p["order"]
    seen = set()
    for p in parts:
        for nid, (rp, d, o) in p["tests"].items():
            if nid not in seen:
                seen.add(nid)
                tests.append(nid)
            if rp:
                tfile[nid] = rp
            dur[nid] = dur.get(nid, 0.0) + (d or 0.0)
            if o:
                outcome[nid] = o
    tests.sort()
    for nid in tests:
        if nid not in tfile:
            tfile[nid] = nid.split("::", 1)[0]
    # ---- files and module names
    tracked = [f for f in git(arena, "ls-files", "-z").split("\0") if f]
    pyfiles = sorted(f for f in tracked if f.endswith(".py") and os.path.isfile(os.path.join(arena, f)))
    loaded = {}
    for p in parts_all:
        loaded.update(p["modules"])
    loaded = {n: rp for n, rp in loaded.items() if rp in set(pyfiles)}
    modnames, roots = module_names(pyfiles, loaded)
    # compiled extension modules of the repository's packages loaded in any process: known module names for the
    # static picture (imports of their names are uses like any other); pseudo path "ext:<name>"
    ext_modules = {}
    for p in parts_all:
        for n, f in (p.get("ext_modules") or {}).items():
            ext_modules.setdefault(n, f)
    known = set(modnames.values()) | set(ext_modules)
    summ = {}
    for rp in pyfiles:
        try:
            with open(os.path.join(arena, rp), encoding="utf-8") as fh:
                src = fh.read()
        except (OSError, UnicodeDecodeError):
            continue
        s = static.summarize(src, rp, modnames[rp], rp.endswith("__init__.py"), known)
        if s is not None:
            summ[rp] = s
    for rp, s in summ.items():
        s["_blocks_by_q"] = {}
        for b in s["blocks"]:
            s["_blocks_by_q"].setdefault(b[0], []).append(b)
        s["_classes"] = {c[0] for c in s["classes"]}
    # ---- contexts
    both = parts + cold_parts
    ctx_names = sorted({c for p in both for c in p["contexts"]} | {c for p in both for c in p["opens"]}
                       | {c for p in both for c in p["lists"]} | {l[2] for p in both for l in p["loads"]}
                       | {i[0] for p in both for i in p["imports"]} | {c for p in both for c in p.get("spawns", {})}
                       | {x[1] for p in both for x in p.get("ext_loads", ())} | {"s:", "e:"})
    cid = {c: i for i, c in enumerate(ctx_names)}

    def code_evidence(ps):
        evidence = {}
        for p in ps:
            codes = p["codes"]
            keymap = {}
            for ctx, idxs in p["contexts"].items():
                c = cid[ctx]
                for k in idxs:
                    key = keymap.get(k)
                    if key is None:
                        rp, line, qual = codes[k]
                        key = keymap[k] = (rp, map_code_to_block(rp, line, qual, summ.get(rp)))
                    s = evidence.get(key)
                    if s is None:
                        s = evidence[key] = set()
                    s.add(c)
        return {k: tuple(sorted(v)) for k, v in evidence.items()}

    def file_evidence(ps):
        opens, lists = {}, {}
        for p in ps:
            for ctx, paths in p["opens"].items():
                for rp in paths:
                    if ctx == "l:" + rp or ctx == "m:" + rp:
                        continue  # a module reading its own source while being imported or collected
                    opens.setdefault(rp, set()).add(cid[ctx])
            for ctx, paths in p["lists"].items():
                for rp in paths:
                    lists.setdefault(rp, set()).add(cid[ctx])
        return ({k: tuple(sorted(v)) for k, v in opens.items()}, {k: tuple(sorted(v)) for k, v in lists.items()})

    evidence = code_evidence(parts)
    evidence_cold = code_evidence(cold_parts)
    opens, lists = file_evidence(parts)
    opens_cold, lists_cold = file_evidence(cold_parts)
    fwd_parts = [p for p in cold_parts if p.get("cold", {}).get("direction") == "fwd"]
    rev_parts = [p for p in cold_parts if p.get("cold", {}).get("direction") != "fwd"]
    evidence_fwd = code_evidence(fwd_parts)
    evidence_rev = code_evidence(rev_parts)
    opens_fwd = file_evidence(fwd_parts)[0]
    opens_rev = file_evidence(rev_parts)[0]
    spawns = sorted({cid[c] for p in both for c, ev in p.get("spawns", {}).items() if ev})
    # programs started per context (base names); a context whose programs are all build tools is told apart by
    # select (see Selector.spawn_tests)
    spawn_progs = {}
    for p in both:
        for c, ev in p.get("spawns", {}).items():
            for e in ev:
                spawn_progs.setdefault(cid[c], set()).add(e.partition(":")[2])
    spawn_progs = {k: sorted(v) for k, v in spawn_progs.items()}
    loads = {}
    for p in both:
        for name, rp, parent in p["loads"]:
            loads.setdefault(rp, set()).add(cid[parent])
        for name, parent in p.get("ext_loads", ()):
            if name in ext_modules:
                loads.setdefault("ext:" + name, set()).add(cid[parent])
    name2file = {}
    for rp, n in modnames.items():
        name2file.setdefault(n, rp)
    for n, rp in loaded.items():
        name2file.setdefault(n, rp)
    for n in ext_modules:
        name2file.setdefault(n, "ext:" + n)
    dimports = {}
    for p in both:
        for ctx, name in p["imports"]:
            rp = name2file.get(name)
            if rp:
                dimports.setdefault(rp, set()).add(cid[ctx])
    loads = {k: tuple(sorted(v)) for k, v in loads.items()}
    dimports = {k: tuple(sorted(v)) for k, v in dimports.items()}
    # ---- fixtures
    fixtures, fixnames, fixscope = {}, {}, {}
    doctests = set()
    for p in parts:
        fixtures.update(p["fixtures"])
        fixnames.update(p["fixnames"])
        doctests.update(p.get("doctests", ()))
        fixscope.update(p["fixscope"])
    plugins = sorted({x for p in parts for x in p["plugins"]})
    first = parts[0]
    for p in parts:
        if p["worker"] != "main" or len(p["tests"]):
            first = p
            break
    collected_files = sorted({c[2:] for c in ctx_names if c.startswith("m:")})
    # ---- users index
    users = {}
    for rp, s in summ.items():
        for site, items in s["uses"].items():
            for it in items:
                users.setdefault(it, []).append((rp, site))
    users = {k: sorted(set(v)) for k, v in users.items()}
    importers = {}
    for rp, s in summ.items():
        for site, mods in s["imps"].items():
            for m in mods:
                importers.setdefault(m, []).append((rp, site))
    importers = {k: sorted(set(v)) for k, v in importers.items()}
    dyn_prefix, dyn_any, dyn_unrec = {}, [], set()
    for rp, s in summ.items():
        for site, items in s["dynimp"].items():
            for it in items:
                kind, val = it.split("\0", 1)
                if kind.endswith("!"):
                    dyn_unrec.add((rp, site))
                    kind = kind[:-1]
                if kind == "any":
                    dyn_any.append((rp, site))
                else:
                    dyn_prefix.setdefault(val, []).append((rp, site))
    for s in summ.values():
        s.pop("_blocks_by_q", None)
    for n in sorted(ext_modules):
        if n not in set(modnames.values()):
            modnames["ext:" + n] = n
    # ---- cold pass bookkeeping: test files whose cold recording is missing (child failed, timed out, not run)
    cold_state = {"enabled": False}
    for p in parts:
        if p.get("cold"):
            cold_state = dict(p["cold"])
            break
    if cold_parts:
        cold_state["enabled"] = True
    test_files_main = sorted(set(tfile[t] for t in tests))
    done_rev = {p.get("cold", {}).get("file") for p in rev_parts}
    done_fwd = {p.get("cold", {}).get("file") for p in fwd_parts}
    bad = {k.split(" ", 1)[1] for k, v in (cold_summary or {}).items() if v != "ok" and " " in k}
    cold_missing = sorted(f for f in test_files_main
                          if f not in done_rev or (fwd_parts and f not in done_fwd) or f in bad)
    cold_state["missing"] = cold_missing
    # tests that pass in the main run but fail when their file runs alone in reverse order depend on state left by
    # other tests (order-dependent tests); select adds them to every selection with a code change
    cold_outcome = {}
    for p in cold_parts:
        for nid, (rp, d, o) in p["tests"].items():
            if o and cold_outcome.get(nid) != "failed":
                cold_outcome[nid] = o
    order_dep = sorted(t for t in tests if outcome.get(t) == "passed" and cold_outcome.get(t) == "failed")
    cold_state["children"] = len(cold_parts)
    cold_state["two_orders"] = bool(fwd_parts)
    return {
        "tests": tests, "tfile": tfile, "duration": dur, "outcome": outcome,
        "ctx": ctx_names, "evidence": evidence, "opens": opens, "lists": lists, "loads": loads,
        "dimports": dimports, "fixtures": fixtures, "fixnames": fixnames, "fixscope": fixscope,
        "doctests": sorted(doctests),
        "plugins": plugins, "collected_files": collected_files,
        "ini": first.get("ini", {}), "rootdir": first.get("rootdir", "."), "args": first.get("args", []),
        "inifile": first.get("inifile"),
        "modnames": modnames, "roots": roots, "summ": summ, "users": users, "importers": importers,
        "dyn_prefix": {k: sorted(set(v)) for k, v in dyn_prefix.items()}, "dyn_any": sorted(set(dyn_any)),
        "dyn_unrec": sorted(dyn_unrec),
        "pyfiles": pyfiles, "tracked": sorted(tracked),
        "evidence_cold": evidence_cold, "opens_cold": opens_cold, "lists_cold": lists_cold,
        "evidence_fwd": evidence_fwd, "evidence_rev": evidence_rev, "opens_fwd": opens_fwd, "opens_rev": opens_rev,
        "spawns": spawns, "spawn_progs": spawn_progs, "cold": cold_state, "order_dep": order_dep, "ext_modules": ext_modules,
        "order": _dedup(order) if len([p for p in parts if p["tests"]]) == 1 else None,
        "pytest_version": first.get("pytest", ""), "python_version": first.get("python", ""),
    }


def static_indexes(summ):
    users = {}
    for rp, s in summ.items():
        for site, items in s["uses"].items():
            for it in items:
                users.setdefault(it, []).append((rp, site))
    importers = {}
    for rp, s in summ.items():
        for site, mods in s["imps"].items():
            for m in mods:
                importers.setdefault(m, []).append((rp, site))
    dyn_prefix, dyn_any, dyn_unrec = {}, [], set()
    for rp, s in summ.items():
        for site, items in s["dynimp"].items():
            for it in items:
                kind, val = it.split("\0", 1)
                if kind.endswith("!"):
                    dyn_unrec.add((rp, site))
                    kind = kind[:-1]
                if kind == "any":
                    dyn_any.append((rp, site))
                else:
                    dyn_prefix.setdefault(val, []).append((rp, site))
    return {"dyn_unrec": sorted(dyn_unrec),"users": {k: sorted(set(v)) for k, v in users.items()},
            "importers": {k: sorted(set(v)) for k, v in importers.items()},
            "dyn_prefix": {k: sorted(set(v)) for k, v in dyn_prefix.items()}, "dyn_any": sorted(set(dyn_any))}


def restatic(base_dir):
    """Development helper: recompute the static picture of an existing baseline from the (clean) arena, keeping
    the recorded evidence. Not used by the benchmark runner (which always builds complete baselines)."""
    p = os.path.join(base_dir, "baseline.pkl")
    with open(p, "rb") as fh:
        data = pickle.load(fh)
    arena = data["meta"]["arena"]
    known = set(data["modnames"].values())
    summ = {}
    for rp in data["pyfiles"]:
        src = git(arena, "show", "HEAD:" + rp)
        s = static.summarize(src, rp, data["modnames"][rp], rp.endswith("__init__.py"), known)
        if s is not None:
            s["_classes"] = {c[0] for c in s["classes"]}
            summ[rp] = s
    data["summ"] = summ
    data.update(static_indexes(summ))
    data["meta"]["format"] = FORMAT
    with open(p, "wb") as fh:
        pickle.dump(data, fh, protocol=4)


if __name__ == "__main__":
    restatic(sys.argv[1])
