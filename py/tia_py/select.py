"""`select`: tests for the working-tree diff (vs HEAD) from a baseline. Runs no test, modifies nothing."""
import fnmatch
import json
import os
import pickle
import posixpath
import re
import subprocess
import time

try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None
import configparser

from . import compiled
from . import config as C
from . import static
from .baseline import FORMAT, env_digest

MEMO_DECORATORS = {"lru_cache", "cache", "cached_property", "cached", "memoize", "memoized"}

# pyproject.toml tables that cannot change a pytest run when the installed environment is unchanged and no test
# read the file (pytest reads only its own table; build backends only act when the project is (re)installed).
PYPROJECT_RISKY = ("build-system", "project", "dependency-groups", "tool.pytest", "tool.setuptools",
                   "tool.setuptools_scm", "tool.hatch", "tool.poetry", "tool.pdm", "tool.uv", "tool.flit",
                   "tool.maturin", "tool.scikit-build", "tool.meson-python", "tool.pixi")
PYPROJECT_SAFE_PROJECT = ("project.urls", "project.description", "project.readme", "project.authors",
                          "project.maintainers", "project.keywords", "project.classifiers", "project.license",
                          "project.license-files")


def git(arena, *args, check=True):
    p = subprocess.run(["git", "-C", arena, *args], capture_output=True)
    if check and p.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), p.stderr.decode(errors="replace").strip()))
    return p.stdout


def git_changes(arena, base="HEAD"):
    """[(status, path)] of the working tree vs the base commit (commits since the base, staged and unstaged edits)
    plus untracked files that are not ignored (status A)."""
    out = git(arena, "diff", base, "--name-status", "--no-renames", "-z").decode("utf-8", "surrogateescape")
    toks = [t for t in out.split("\0") if t != ""]
    res = {}
    i = 0
    while i + 1 < len(toks):
        st, path = toks[i], toks[i + 1]
        res[path] = "D" if st.startswith("D") else ("A" if st.startswith("A") else "M")
        i += 2
    unt = git(arena, "ls-files", "--others", "--exclude-standard", "-z").decode("utf-8", "surrogateescape")
    for p in unt.split("\0"):
        if p and p not in res:
            res[p] = "A"
    return [(st, p) for p, st in sorted(res.items())]


# programs that only read the inputs their build files declare (see Selector.spawn_tests); installation steps that
# copy whole directories (install_subdir, package_data) run at install time, not while tests run, so they do not count
BUILD_TOOLS = frozenset({"ninja", "ninja-build", "samu", "make", "gmake", "meson", "cmake", "scons", "cargo", "maturin",
                         "bazel", "waf"})
# programs that report on the system (CPU count, OS name, fonts, loader cache) and read no project file; started for
# example by CPU-count helpers and `platform` at import time
SYSTEM_INFO_TOOLS = frozenset({"lscpu", "uname", "nproc", "getconf", "sysctl", "sw_vers", "ldconfig", "hostname",
                               "arch", "fc-list", "fc-match", "pgrep", "ps", "free", "vm_stat", "wmic", "systeminfo"})
_MESON = ("meson.build", "meson.options", "meson_options.txt", "CMakeLists.txt")
BUILD_TOOL_FILES = {"ninja": _MESON, "ninja-build": _MESON, "samu": _MESON, "meson": _MESON,
                    "make": ("Makefile", "makefile", "GNUmakefile", "CMakeLists.txt"),
                    "gmake": ("Makefile", "makefile", "GNUmakefile", "CMakeLists.txt"),
                    "cmake": ("CMakeLists.txt",), "cargo": ("Cargo.toml", "build.rs"),
                    "maturin": ("Cargo.toml", "build.rs"), "scons": ("SConstruct", "SConscript"),
                    "bazel": ("BUILD", "BUILD.bazel"), "waf": ("wscript",)}
BUILD_GLOB = re.compile(r"\bGLOB(?:_RECURSE)?\b|\bglob\s*\(|wildcard|\bos\.walk|\blistdir|\bscandir|\brglob")
# libraries that run Python callables in other processes (process pools); code they run there is not recorded
POOL_LIBS = ("multiprocessing", "concurrent.futures", "joblib", "loky", "billiard", "pathos", "dask", "distributed",
             "ray", "mpi4py", "ipyparallel")

_DEBUG_GLOB = bool(os.environ.get("TIA_PY_DEBUG_GLOB"))   # development switch: say why an answer became global


class TimeLimit(Exception):
    """The selection ran out of its time limit (select_max_seconds / --max-seconds)."""


class Result:
    """Selection under construction. Evidence groups (`ev`) and safety groups (`reason`) carry the tests each rule
    adds; setting `run_all` records the rule that forced it (the last safety reason added)."""

    def __init__(self):
        self.precise = set()
        self.safety = set()
        self.reasons = []
        self.evidence_groups = []
        self.all_reasons = []
        self.changed = []
        self.whole_files = set()

    @property
    def run_all(self):
        return bool(self.all_reasons)

    @run_all.setter
    def run_all(self, value):
        if not value:
            return
        last = self.reasons[-1] if self.reasons else None
        r = {"path": last["path"], "rule": last["rule"], "detail": last["detail"]} if last else \
            {"path": "", "rule": "unknown", "detail": ""}
        if r not in self.all_reasons:
            self.all_reasons.append(r)

    def reason(self, path, rule, detail, tests, unit=""):
        tests = set(tests)
        self.safety |= tests
        self.reasons.append({"path": path, "rule": rule, "detail": detail, "unit": unit, "_tests": tests})

    def ev(self, path, rule, unit, tests, detail=""):
        """Evidence: the recording shows these tests executed the changed unit or read the changed file."""
        tests = set(tests)
        self.precise |= tests
        if tests:
            self.evidence_groups.append({"path": path, "rule": rule, "unit": unit, "detail": detail,
                                         "_tests": tests})


def load_baseline(base_dir):
    with open(os.path.join(base_dir, "baseline.pkl"), "rb") as fh:
        return pickle.load(fh)


class Selector:
    def __init__(self, arena, base_dir, base=None, ref=None, overrides=None, B=None, max_seconds=None):
        self.arena = os.path.realpath(arena)
        self.t_start = time.monotonic()
        if B is None:
            B = load_baseline(base_dir)
        if B["meta"].get("format") != FORMAT:
            raise RuntimeError("baseline format %s, expected %s: rebuild the baseline" % (B["meta"].get("format"), FORMAT))
        self.B = B
        self.base = base or "HEAD"
        self.ref = ref
        self.cfg = dict(B["meta"]["config"])
        for k in ("ignore", "docs", "run_all"):
            if overrides and overrides.get(k):
                self.cfg[k] = list(self.cfg.get(k, [])) + list(overrides[k])
        self.match = C.matchers(self.cfg)
        lim = max_seconds if max_seconds is not None else (
            (overrides or {}).get("select_max_seconds") or self.cfg.get("select_max_seconds") or 0)
        self.deadline = self.t_start + float(lim) if lim and float(lim) > 0 else None
        self.max_seconds = float(lim or 0)
        self.tests = B["tests"]
        self.all_tests = frozenset(self.tests)
        self.by_file = {}
        for t in self.tests:
            self.by_file.setdefault(B["tfile"][t], []).append(t)
        self.test_files = set(self.by_file)
        dt = B.get("doctests")
        self.doctests = set(dt) if dt is not None else None   # None: older baseline, doctest items unknown
        self.summ = B["summ"]
        self.modnames = B["modnames"]
        self.mod2file = {}
        for rp, n in sorted(self.modnames.items()):
            self.mod2file.setdefault(n, rp)
        self.plugins = set(B["plugins"])
        self.ctx = B["ctx"]
        cold = B.get("cold") or {}
        self.cold_ok = bool(cold.get("enabled")) and bool(cold.get("children"))
        self.cold_missing = set(cold.get("missing") or ())
        self.ev_cold = B.get("evidence_cold") or {}
        self.ev_fwd = B.get("evidence_fwd") or {}
        self.ev_rev = B.get("evidence_rev") or {}
        self.two_orders = bool(cold.get("two_orders"))
        if os.environ.get("TIA_PY_DEBUG_NO_COLD"):   # development comparison only: Phase 1 behaviour
            self.ev_cold, B["opens_cold"], B["lists_cold"], self.cold_ok, B["order_dep"] = {}, {}, {}, True, []
            self._state_widen = lambda *a, **k: set()
        self.opens_cold = B.get("opens_cold") or {}
        self.lists_cold = B.get("lists_cold") or {}
        od = B.get("order")
        self.order_ix = {t: i for i, t in enumerate(od)} if od else None
        self._bev = {}
        self._state = {}
        self.state_hits = {}   # (path, unit) -> tests added because state crosses tests there
        self._exp = {}
        self._fix_tests = None
        self._evmod = {}
        self._blocks_by_file = None

    # ------------------------------------------------------------------ helpers: tests in scopes
    def tests_under(self, d):
        memo = self.__dict__.setdefault("_under", {})
        r = memo.get(d)
        if r is None:
            if d in ("", "."):
                r = frozenset(self.tests)
            else:
                pre = d.rstrip("/") + "/"
                r = frozenset(t for f, ts in self.by_file.items() if f.startswith(pre) for t in ts)
            memo[d] = r
        return set(r)

    def conftest_scope(self, rp):
        return self.tests_under(posixpath.dirname(rp))

    def fixture_tests(self, key):
        if self._fix_tests is None:
            m = {}
            for t, keys in self.B["fixtures"].items():
                for k in keys:
                    m.setdefault(k, set()).add(t)
            self._fix_tests = m
        ts = self._fix_tests.get(key)
        if ts:
            return ts & self.all_tests
        scope = self.B["fixscope"].get(key)
        base = scope[1] if scope else ""
        if not base:
            return set(self.tests)
        return {t for t in self.tests if t == base or t.startswith(base + "::") or t.startswith(base + "/")}

    def is_test_module(self, rp):
        return rp in self.test_files or rp in self.B["collected_files"]

    def is_conftest(self, rp):
        return posixpath.basename(rp) == "conftest.py"

    # ------------------------------------------------------------------ context expansion
    def expand(self, c):
        """context id -> ("tests", set) | ("load", relpath) | ("global", None)"""
        r = self._exp.get(c)
        if r is not None:
            return r
        name = self.ctx[c]
        kind, val = name[:2], name[2:]
        if kind == "t:":
            r = ("tests", {val} & self.all_tests)
        elif kind == "f:":
            r = ("tests", self.fixture_tests(val))
        elif kind == "m:":
            r = ("tests", set(self.by_file.get(val, ())))
        elif kind == "l:":
            if self.is_test_module(val):
                r = ("tests", set(self.by_file.get(val, ())))
            elif self.is_conftest(val):
                r = ("tests", self.conftest_scope(val))
            elif val in self.plugins:
                r = ("global", None)
            else:
                r = ("load", val)
        else:
            r = ("global", None)
        self._exp[c] = r
        return r

    def block_evidence(self, rp, bid):
        """Contexts that executed the block in the main run or in the cold pass."""
        key = (rp, bid)
        r = self._bev.get(key)
        if r is None:
            a = self.B["evidence"].get(key, ())
            b = self.ev_cold.get(key, ())
            r = self._bev[key] = tuple(sorted(set(a) | set(b))) if b else a
        return r

    def _ctx_tests(self, ctxs):
        out = set()
        for c in ctxs:
            k, v = self.expand(c)
            if k == "tests":
                out |= v
        return out

    def _state_widen(self, main, cold, fwd=None, rev=None):
        """Cross-test state (DEV_NOTES "Cross-test state"). `main`/`cold`: contexts that executed a block (or opened
        a file) in the main run and in the cold pass; `fwd`/`rev`: the cold pass split by direction (each test file
        alone in a fresh process, tests in forward / reverse order). A test file whose set of executing tests
        differs between the passes shows state crossing tests there (the passes differ only in what ran before each
        test). Under the cache model (a test that needs a value computes it unless an earlier test in the same
        process already did) the tests of that file that may consume the value lie between the first executor of
        the forward pass and the last executor of the reverse pass, in run order; those are returned. Test files
        without a cold recording, or a baseline without the cold pass, give whole files."""
        tm = self._ctx_tests(main)
        tfile = self.B["tfile"]
        if not self.cold_ok:
            files = {tfile[t] for t in tm | self._ctx_tests(cold)}
            out = set()
            for f in files:
                out.update(self.by_file.get(f, ()))
            return out
        tc = self._ctx_tests(cold)
        files = {tfile[t] for t in tm ^ tc}
        tf = tr = None
        if fwd is not None and self.two_orders:
            tf, tr = self._ctx_tests(fwd), self._ctx_tests(rev)
            files |= {tfile[t] for t in tf ^ tr}
        if self.cold_missing:
            files |= {tfile[t] for t in tm if tfile[t] in self.cold_missing}
        out = set()
        order = self.order_ix
        big = 1 << 30
        lo, hi = {}, {}
        if order is not None:
            if tf is not None:
                for t in tf:
                    f, k = tfile[t], order.get(t, -1)
                    lo[f] = min(lo.get(f, big), k)
                for t in tr:
                    f, k = tfile[t], order.get(t, big)
                    hi[f] = max(hi.get(f, -1), k)
            else:
                # reverse pass only: the last test of a file that needs a value is among its executors
                for t in tm | tc:
                    f, k = tfile[t], order.get(t, big)
                    hi[f] = max(hi.get(f, -1), k)
        for f in files:
            ts = self.by_file.get(f, ())
            if order is None or f in self.cold_missing or f not in hi or (tf is not None and f not in lo):
                out.update(ts)
                continue
            a, b = lo.get(f, -1), hi[f]
            out.update(t for t in ts if a <= order.get(t, b) <= b)
        return out

    def state_tests(self, rp, bid):
        key = (rp, bid)
        r = self._state.get(key)
        if r is None:
            r = self._state[key] = self._state_widen(self.B["evidence"].get(key, ()), self.ev_cold.get(key, ()),
                                                     self.ev_fwd.get(key, ()), self.ev_rev.get(key, ()))
        return r

    def state_tests_file(self, path):
        key = ("<open>", path)
        r = self._state.get(key)
        if r is None:
            r = self._state[key] = self._state_widen(
                [c for c in self.B["opens"].get(path, ()) if self.ctx[c] != "e:"],
                [c for c in self.opens_cold.get(path, ()) if self.ctx[c] != "e:"],
                self.B.get("opens_fwd", {}).get(path, ()), self.B.get("opens_rev", {}).get(path, ()))
        return r

    def evidence_module(self, rp):
        """Tests that executed any function of the module (contexts of loads of source modules excluded)."""
        r = self._evmod.get(rp)
        if r is not None:
            return r
        if self._blocks_by_file is None:
            bb = {}
            for (f, bid) in set(self.B["evidence"]) | set(self.ev_cold):
                bb.setdefault(f, []).append(bid)
            self._blocks_by_file = bb
        out = set()
        for bid in self._blocks_by_file.get(rp, ()):
            if bid == "<load>":
                continue
            for c in self.block_evidence(rp, bid):
                k, v = self.expand(c)
                if k == "tests":
                    out |= v
            if not os.environ.get("TIA_PY_DEBUG_NETSTATE0"):
                out |= self.state_tests(rp, bid)
        self._evmod[rp] = out
        return out

    # ------------------------------------------------------------------ names
    def exported(self, rp):
        s = self.summ.get(rp)
        if s is None:
            return None
        if s["all"] == "dyn":
            return None
        if isinstance(s["all"], list):
            return set(s["all"])
        names = {n for n in s["binds"] if not n.startswith("_") and n != "*"}
        for t in s["stars"]:
            trp = self.mod2file.get(t)
            if trp and trp != rp:
                sub = self.exported_noall(trp, depth=1)
                if sub is None:
                    return None
                names |= sub
        return names

    def exported_noall(self, rp, depth):
        if depth > 8:
            return None
        s = self.summ.get(rp)
        if s is None:
            return set()
        if s["all"] == "dyn":
            return None
        if isinstance(s["all"], list):
            return set(s["all"])
        names = {n for n in s["binds"] if not n.startswith("_") and n != "*"}
        for t in s["stars"]:
            trp = self.mod2file.get(t)
            if trp and trp != rp:
                sub = self.exported_noall(trp, depth + 1)
                if sub is None:
                    return None
                names |= sub
        return names

    def callee_mutations(self, mod, name, depth=0, seen=None):
        """(module, name) objects mutated by calling the in-repository callable mod.name (statically, 2 levels)."""
        if seen is None and depth == 0:
            # a top-level query only depends on (mod, name): memoised (the net asks the same ones many times)
            memo = self.__dict__.setdefault("_cm_memo", {})
            r = memo.get((mod, name))
            if r is None:
                r = memo[(mod, name)] = frozenset(self.callee_mutations(mod, name, 0, set()))
            return set(r)
        if seen is None:
            seen = set()
        key = (mod, name)
        if key in seen or depth > 2:
            return set()
        seen.add(key)
        rp = self.mod2file.get(mod)
        s = self.summ.get(rp) if rp else None
        if s is None:
            return set()
        out = set()
        al = s.get("aliases", {}).get(name)
        if al and name not in set(s["binds"]) - set(s.get("aliases", {})):
            for t in al:
                if t[0] == "attr":
                    out |= self.callee_mutations(t[1], t[2], depth, seen)
            return out
        pre = name + "."
        for b in s["blocks"]:
            q = b[0]
            if q == name or q.startswith(pre):
                bid = "%s@%d" % (q, b[1])
                for m in s["muts"].get(bid, ()):
                    out.add(tuple(m.split("\0", 1)))
                for c in s["calls"].get(bid, ()):
                    cm, cn = c.split("\0", 1)
                    out |= self.callee_mutations(cm, cn, depth + 1, seen)
        return out

    # ------------------------------------------------------------------ the safety net
    def net(self, seeds, unknown_mods=(), include_self=True):
        """Tests that can observe changed load-level objects.
        seeds: [(module relpath, set of names)]; unknown_mods: module relpaths whose load-level state changed in
        an unknown way. Returns (tests, global_flag)."""
        tests = set()
        glob = False
        queue = []
        done = set()
        done_mods = set()
        done_sites = set()

        parent = {}
        cur = [None]

        def push(m, n):
            k = (m, n)
            if k not in done:
                done.add(k)
                queue.append(k)
                if _DEBUG_GLOB:
                    parent[k] = cur[0]

        def mod_changed(rp):
            if rp in done_mods:
                return
            done_mods.add(rp)
            nonlocal tests
            if include_self:
                tests |= self.evidence_module(rp)
            for c in self.B["dimports"].get(rp, ()):
                k, v = self.expand(c)
                if k == "tests":
                    tests |= v

        def unknown(rp):
            s = self.summ.get(rp)
            m = self.modnames.get(rp)
            if s is None or m is None:
                return
            if _DEBUG_GLOB:
                cur[0] = ("unknown", rp, cur[0])
            mod_changed(rp)
            push(m, "*")
            for n in s["binds"]:
                push(m, n)
            for i in range(len(s["stmts"])):
                for x in s["muts"].get("#%d" % i, ()):
                    push(*x.split("\0", 1))
                for x in s["calls"].get("#%d" % i, ()):
                    for mm in self.callee_mutations(*x.split("\0", 1)):
                        push(*mm)

        for rp, names in seeds:
            m = self.modnames.get(rp)
            if m is None:
                continue
            mod_changed(rp)
            for n in names:
                push(m, n)
        pending_unknown = list(unknown_mods)
        while queue or pending_unknown:
            self.check_time()
            if glob:
                break   # the net reached session start-up: the answer is run_all, the rest cannot change it
            while pending_unknown:
                unknown(pending_unknown.pop())
            if not queue:
                break
            m, n = queue.pop()
            cur[0] = (m, n)
            rp = self.mod2file.get(m)
            users = list(self.B["users"].get("%s\0%s" % (m, n), ()))
            if n != "*":
                users += self.B["users"].get("%s\0*" % m, ())
            for urp, site in self.B["users"].get("%s\0*doctest*" % m, ()):
                if site.startswith("#"):
                    users.append((urp, site))
                    continue
                for c in self.block_evidence(urp, site):
                    k, v = self.expand(c)
                    if k == "tests":
                        tests |= v & self.doctests if self.doctests is not None else v
                    elif k == "load":
                        pending_unknown.append(v)
                    else:
                        glob = True
            users += self._dyn_users(m)
            restrict = self._dyn_restrict(m)
            # star consumers: `from m import *` re-binds every exported name
            if rp is not None:
                ex = None if n == "*" else self.exported(rp)
                if n == "*" or ex is None or n in ex:
                    for urp, site in self.B["users"].get("%s\0*star*" % m, ()):
                        um = self.modnames.get(urp)
                        if um is not None:
                            push(um, n)
                            mod_changed(urp)
            for urp, site in users:
                if site.startswith("#"):
                    if self.is_test_module(urp):
                        tests |= set(self.by_file.get(urp, ()))
                        continue
                    if self.is_conftest(urp):
                        tests |= self.conftest_scope(urp)
                        continue
                    if urp in self.plugins:
                        glob = True
                        continue
                    s = self.summ.get(urp)
                    um = self.modnames.get(urp)
                    if s is None or um is None:
                        continue
                    i = int(site[1:])
                    if i >= len(s["stmts"]):
                        continue
                    if site in s["ext"]:
                        pending_unknown.append(urp)
                    binds = s["stmts"][i]["binds"]
                    fr = s["stmts"][i].get("from")
                    if fr is not None and n != "*":
                        # `from m import a, b`: only the local names bound to m.n change
                        binds = [loc for loc, bm, bn in fr if bm == m and bn in (n, "*")]
                    for b in binds:
                        if b != "*":
                            push(um, b)
                    for x in s["muts"].get(site, ()):
                        push(*x.split("\0", 1))
                    for x in s["calls"].get(site, ()):
                        for mm in self.callee_mutations(*x.split("\0", 1)):
                            push(*mm)
                    mod_changed(urp)
                else:
                    rs = restrict.get((urp, site))
                    key = (urp, site, m if rs is not None else None)
                    if key in done_sites:
                        continue   # same site, same contribution
                    done_sites.add(key)
                    if rs is not None:
                        t2, l2, g2 = self._expand_ctxs(rs)
                        tests |= t2
                        for v in l2:
                            if v not in done_mods:
                                pending_unknown.append(v)
                        glob = glob or g2
                        # a test may get the module from a cache another test filled (review R6)
                        tests |= self.state_tests(urp, site)
                        continue
                    t2, l2, g2 = self._evx(urp, site)
                    if g2 and _DEBUG_GLOB:
                        import sys
                        chain, k = [], (m, n)
                        while k is not None and len(chain) < 30:
                            chain.append(k)
                            k = parent.get(k) if isinstance(k, tuple) and len(k) == 2 else (k[2] if k else None)
                        print("tia-py debug: net name %s.%s used by %s %s; chain %s" % (m, n, urp, site, chain),
                              file=sys.stderr)
                    tests |= t2
                    for v in l2:
                        if v not in done_mods:
                            pending_unknown.append(v)
                    glob = glob or g2
                    if not os.environ.get("TIA_PY_DEBUG_NETSTATE0"):
                        tests |= self.state_tests(urp, site)
        return tests, glob

    def _evx(self, rp, bid):
        """Memoised expansion of a block's evidence: (tests, source modules whose import ran it, global?)."""
        memo = self.__dict__.setdefault("_evxm", {})
        r = memo.get((rp, bid))
        if r is None:
            tests, loads, glob = set(), [], False
            for c in self.block_evidence(rp, bid):
                k, v = self.expand(c)
                if k == "tests":
                    tests |= v
                elif k == "load":
                    loads.append(v)
                else:
                    glob = True
                    if _DEBUG_GLOB:
                        import sys
                        print("tia-py debug: global evidence %s %s (%s)" % (rp, bid, self.ctx[c]), file=sys.stderr)
            r = memo[(rp, bid)] = (frozenset(tests), tuple(sorted(set(loads))), glob)
        return r

    def _dyn_users(self, m):
        """Dynamic-import sites that can hand out module m's objects. `importlib.import_module` calls are recorded at
        baseline with the module each call imported: a site that never imported m (the module existed and was not
        imported; its file is unchanged in existence) cannot give its code m's objects unless what the site
        computes changes, and that needs a change the site's own rules see (code it executes, files it reads).
        So recorded sites count only for modules some process imported dynamically at baseline; `__import__` sites
        (not recorded), recordings without that information, and modules outside the repository keep every site."""
        memo = self.__dict__.setdefault("_dynu", {})
        r = memo.get(m)
        if r is not None:
            return r
        out = []
        for pre, lst in self.B["dyn_prefix"].items():
            if m.startswith(pre) or pre.startswith(m + "."):
                out += lst
        out += self.B["dyn_any"]
        unrec = self.B.get("dyn_unrec")
        rp = self.mod2file.get(m)
        if unrec is not None and rp is not None and rp not in self.B["dimports"]:
            unrec = set(map(tuple, unrec))
            out = [u for u in out if tuple(u) in unrec]
        elif unrec is not None and rp is not None:
            # m was imported dynamically, in the contexts dimports lists: a recorded site inside a function imported
            # it only if it ran in one of those contexts (load-level sites are kept)
            unrec = set(map(tuple, unrec))
            dctx = set(self.B["dimports"][rp])
            out = [u for u in out if tuple(u) in unrec or u[1].startswith("#")
                   or not dctx.isdisjoint(self.block_evidence(u[0], u[1]))]
        memo[m] = out
        return out

    def _dyn_restrict(self, m):
        """For a module m imported dynamically at baseline: recorded dynamic-import sites inside functions handed out
        m only in the contexts that imported m dynamically, so only those contexts of their evidence count:
        {(file, site): contexts}. Unrecorded sites and load-level sites are not restricted."""
        memo = self.__dict__.setdefault("_dynr", {})
        r = memo.get(m)
        if r is not None:
            return r
        r = {}
        unrec = self.B.get("dyn_unrec")
        rp = self.mod2file.get(m)
        if unrec is not None and rp is not None and rp in self.B["dimports"]:
            unrec = set(map(tuple, unrec))
            dctx = set(self.B["dimports"][rp])
            for u in self._dyn_users(m):
                if tuple(u) not in unrec and not u[1].startswith("#"):
                    r[tuple(u)] = frozenset(dctx.intersection(self.block_evidence(u[0], u[1])))
        memo[m] = r
        return r

    def _expand_ctxs(self, ctxs):
        tests, loads, glob = set(), [], False
        for c in ctxs:
            k, v = self.expand(c)
            if k == "tests":
                tests |= v
            elif k == "load":
                loads.append(v)
            else:
                glob = True
        return tests, loads, glob

    def _dyn_users_at_load(self, m, rp):
        """Dynamic-import sites that can hand out module m's objects to code running while another module is
        imported. A recorded (importlib) site obtains m during the import of module V only if m was imported
        dynamically while V was being imported at baseline (or at session start); if no such import was recorded,
        recorded sites are left out here (their tests are still covered by _dyn_users in the nets).
        Unrecorded sites (`__import__`) and recordings without this information keep every site."""
        users = self._dyn_users(m)
        unrec = self.B.get("dyn_unrec")
        if unrec is None or rp is None:
            return users
        at_load = False
        for c in self.B["dimports"].get(rp, ()):
            k, v = self.expand(c)
            if k != "tests":
                at_load = True
                break
        if at_load:
            return users
        unrec = set(map(tuple, unrec))
        return [u for u in users if tuple(u) in unrec]

    def reach(self, rp):
        """Every test that can load module `rp` (static import closure + dynamic loads)."""
        tests = set()
        glob = False
        start = self.modnames.get(rp)
        seen = set()
        work = [rp]
        while work:
            self.check_time()
            if glob:
                break   # run_all: the rest cannot change the answer
            x = work.pop()
            if x in seen:
                continue
            seen.add(x)
            if self.is_test_module(x):
                tests |= set(self.by_file.get(x, ()))
            elif self.is_conftest(x):
                tests |= self.conftest_scope(x)
            elif x in self.plugins:
                glob = True
            for c in tuple(self.B["loads"].get(x, ())) + tuple(self.B["dimports"].get(x, ())):
                k, v = self.expand(c)
                if k == "tests":
                    tests |= v
                elif k == "load":
                    work.append(v)
                else:
                    glob = True
            m = self.modnames.get(x)
            if m is None:
                continue
            # dynamic-import sites: only those that can hand out m (see _dyn_users; what a recorded site imports does
            # not depend on the content of m)
            importers = list(self.B["importers"].get(m, ())) + list(self._dyn_users(m))
            restrict = self._dyn_restrict(m)
            for urp, site in importers:
                rs = restrict.get((urp, site))
                if rs is not None:
                    t2, l2, g2 = self._expand_ctxs(rs)
                    tests |= t2 | self.state_tests(urp, site)   # review R6
                    work.extend(l2)
                    glob = glob or g2
                    continue
                if site.startswith("#"):
                    work.append(urp)
                else:
                    for c in self.block_evidence(urp, site):
                        k, v = self.expand(c)
                        if k == "tests":
                            tests |= v
                        elif k == "load":
                            work.append(v)
                        else:
                            glob = True
            # importing a submodule loads its package: modules under a package import the package
        return tests, glob

    def sentinel(self, rp):
        """One cheap test whose collection imports module `rp` at baseline (detects a module that no longer
        loads)."""
        seen = set()
        work = [rp]
        cands = set()
        while work and not cands:
            x = work.pop(0)
            if x in seen:
                continue
            seen.add(x)
            for c in sorted(self.B["loads"].get(x, ())):
                k, v = self.expand(c)
                if k == "tests" and v:
                    cands |= v
                elif k == "load":
                    work.append(v)
                elif k == "global":
                    cands |= set(self.tests)
        if not cands:
            return None
        # deterministic across independently built baselines (durations vary between runs): smallest node id
        return min(cands)

    # ------------------------------------------------------------------ main
    def run(self):
        t0 = time.monotonic()
        R = Result()
        meta = self.B["meta"]
        base = git(self.arena, "rev-parse", self.base).decode().strip()
        self.base_sha = base
        changes = git_changes(self.arena, base)
        self._changes = changes
        dirty_after = set(meta.get("dirty_after_run") or ())
        if base != meta["head"]:
            R.reason("", "environment", "base commit %s differs from the baseline's %s" % (base[:12], meta["head"][:12]),
                     ())
            R.run_all = True
        edig, _ = env_digest(meta["site_dirs"])
        if edig != meta["env_digest"]:
            R.reason("", "environment", "installed distributions differ from the baseline", ())
            R.run_all = True
        for status, path in changes:
            if path in dirty_after or self.match["ignore"](path):
                R.changed.append({"path": path, "class": "ignored"})
                continue
            try:
                self.check_time()
                self.one(R, status, path)
            except TimeLimit:
                R.reason(path, "time-limit", "selection not finished within %gs (select_max_seconds / "
                         "--max-seconds): run everything" % self.max_seconds, ())
                R.run_all = True
                R.changed.append({"path": path, "class": "unknown"})
                break
            except Exception as ex:  # never fail silently: widen
                R.reason(path, "unknown-file", "internal error: %s: %s" % (type(ex).__name__, ex), ())
                R.run_all = True
                R.changed.append({"path": path, "class": "unknown"})
        od = set(self.B.get("order_dep") or ()) & self.all_tests
        if od and any(c["class"] in ("source", "test", "compiled") for c in R.changed):
            R.reason("", "order-dependent", "tests that pass in the main run but fail when their file runs alone "
                     "(they depend on state left by other tests)", od)
        return self.finish(R, time.monotonic() - t0)

    def check_time(self):
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise TimeLimit()

    def durations(self):
        """Recorded durations (setup + call + teardown, main pass). A test without one (not run to completion, or
        an older recording) is estimated at the median recorded duration, or 1 s when nothing was recorded."""
        if getattr(self, "_dur", None) is None:
            rec = self.B.get("duration") or {}
            known = sorted(v for t, v in rec.items() if t in self.all_tests and v and v > 0)
            fill = known[len(known) // 2] if known else 1.0
            missing = [t for t in self.tests if not (rec.get(t) or 0) > 0]
            d = {t: (rec.get(t) or 0.0) if (rec.get(t) or 0) > 0 else fill for t in self.tests}
            self._dur = (d, len(missing))
        return self._dur

    def time_of(self, selected, run_all):
        dur, missing = self.durations()
        total = sum(dur.values())
        if run_all:
            sel = total
        else:
            seen = set()
            sel = 0.0
            for x in selected:
                if x in self.all_tests:
                    if x not in seen:
                        seen.add(x)
                        sel += dur[x]
                else:
                    for t in self.by_file.get(x, ()):
                        if t not in seen:
                            seen.add(t)
                            sel += dur[t]
        if total > 0:
            share = sel / total
        else:
            share = 1.0 if run_all or not self.tests else len(selected) / len(self.tests)
        return {"selected_s": round(sel, 3), "total_s": round(total, 3), "share": round(min(1.0, share), 4),
                "estimated_tests": missing}

    def finish(self, R, secs):
        run_all = bool(R.run_all)
        if run_all:
            R.safety |= set(self.tests)
        precise = R.precise & self.all_tests
        safety = (R.safety & self.all_tests) - precise
        whole = sorted(R.whole_files)
        selected = sorted(precise | safety) + [w for w in whole if w not in precise | safety]
        reasons = []
        for r in R.reasons:
            added = len((r["_tests"] & self.all_tests) - precise) if not (run_all and r["rule"] in (
                "environment", "global-config", "unknown-file")) else len(self.all_tests - precise)
            reasons.append({"path": r["path"], "rule": r["rule"], "detail": r["detail"], "added": added})
        reasons.sort(key=lambda r: (r["path"], r["rule"], r["detail"]))
        dedup = []
        for r in reasons:
            if not dedup or dedup[-1] != r:
                dedup.append(r)
        # groups (schema 2): evidence groups list the tests the recording links to the change; safety groups list
        # the tests a safety rule adds beyond the evidence
        gmap = {}
        for g in R.evidence_groups:
            ts = g["_tests"] & self.all_tests
            if ts:
                k = ("evidence", g["rule"], g["path"], g["unit"], g["detail"])
                gmap.setdefault(k, set()).update(ts)
        for w in whole:
            k = ("evidence", "test-file", w, "", "new test file, or a test file whose set of tests may change")
            gmap.setdefault(k, set()).add(w)
        for r in R.reasons:
            ts = (r["_tests"] & self.all_tests) - precise
            if ts:
                k = ("safety", r["rule"], r["path"], r.get("unit", ""), r["detail"])
                gmap.setdefault(k, set()).update(ts)
        groups = [{"reason": k[0], "rule": k[1], "path": k[2], "unit": k[3], "detail": k[4], "tests": sorted(v)}
                  for k, v in sorted(gmap.items())]
        changed = sorted({(c["path"], c["class"]) for c in R.changed})
        all_reasons = sorted({(r["path"], r["rule"], r["detail"]) for r in R.all_reasons})
        return {"schema_version": 2, "engine": "pytest", "status": "ok",
                "base": {"commit": self.B["meta"]["head"], "ref": self.ref},
                "granularity": "tests", "run_all": run_all,
                "run_all_reasons": [{"path": p, "rule": r, "detail": d} for p, r, d in all_reasons],
                "selected": selected, "groups": groups, "time": self.time_of(selected, run_all),
                "changed": [{"path": p, "class": c} for p, c in changed],
                "precise": sorted(precise), "safety": sorted(safety), "safety_reasons": dedup,
                "seconds": round(secs, 3)}

    # ------------------------------------------------------------------ per changed path
    def read_old(self, path):
        c = self.__dict__.setdefault("_old_txt", {})
        if path not in c:
            try:
                c[path] = git(self.arena, "show", "%s:%s" % (self.base_sha, path)).decode("utf-8")
            except (RuntimeError, UnicodeDecodeError):
                c[path] = None
        return c[path]

    def read_new(self, path):
        c = self.__dict__.setdefault("_new_txt", {})
        if path not in c:
            try:
                with open(os.path.join(self.arena, path), encoding="utf-8") as fh:
                    c[path] = fh.read()
            except (OSError, UnicodeDecodeError):
                c[path] = None
        return c[path]

    def one(self, R, status, path):
        is_py = path.endswith(".py")
        if is_py:
            old = self.read_old(path) if status != "A" else None
            new = self.read_new(path) if status != "D" else None
            if (old is None or static.parse(old) is not None) and (status != "M" or path in self.summ or old is None):
                return self.python_file(R, status, path, old, new)
            # not a parseable module at base (e.g. a test data file): non-code rules
        if not is_py and compiled.is_compiled(path) and not self.match["docs"](path) and not self.match["run_all"](path) \
                and not self.match["config"](path) and posixpath.basename(path) not in compiled.BUILD_FILES:
            return self.compiled_file(R, status, path)
        if self.match["run_all"](path):
            R.reason(path, "global-config", "matches a run_all pattern of the config", ())
            R.run_all = True
            R.changed.append({"path": path, "class": "config"})
            return
        if path == self.B.get("inifile") and posixpath.basename(path) not in ("pyproject.toml", "setup.cfg", "tox.ini"):
            R.reason(path, "global-config", "the pytest configuration file of the baseline run", ())
            R.run_all = True
            R.changed.append({"path": path, "class": "config"})
            return
        if self.match["ci"](path) and not is_py:
            return self.noncode(R, status, path)
        if self.match["config"](path) and not is_py:
            return self.config_file(R, status, path)
        return self.noncode(R, status, path)

    def spawn_tests(self, path=None, runs_code=False):
        """Tests that started another program at baseline (its file reads are invisible to the recording).

        Build tools (BUILD_TOOLS: ninja, make, meson, cmake, ...; for example the rebuild an editable install of a
        compiled project starts when the package is imported) read the inputs their build files declare. For a
        `path` that no build file of the repository names (neither its file name nor a longer tail of its path), and
        when no build file globs or lists directories, a context whose programs are all build tools cannot have read
        it and is left out. Programs that only report on the system (SYSTEM_INFO_TOOLS) are always left out.
        Recordings made before program names were recorded leave nothing out. With `runs_code` (the question is
        whether a program can have run the repository's code, not read a file) build tools are always left out:
        they compile sources, they do not run them."""
        progs = self.B.get("spawn_progs") or {}
        tools = {p for c in self.B.get("spawns", ()) for p in progs.get(c, ()) if p in BUILD_TOOLS}
        build_ok = bool(tools) and (runs_code or (path is not None and not self._named_by_build(path, tools)))
        key = "_spawn_b" if build_ok else "_spawn"
        if getattr(self, key, None) is None:
            tests, loads, glob = set(), set(), False
            for c in self.B.get("spawns", ()):
                if self.ctx[c] == "e:":
                    continue
                # build tools are left out only where they start as import-time rebuilds (session start, module
                # loads); a test that runs `make` may run anything its recipes run (review R7)
                at_import = self.ctx[c][:2] in ("s:", "l:")
                if progs.get(c) and all(p in SYSTEM_INFO_TOOLS or (build_ok and at_import and p in BUILD_TOOLS)
                                        for p in progs[c]):
                    continue
                k, v = self.expand(c)
                if k == "tests":
                    tests |= v
                elif k == "load":
                    loads.add(v)
                else:
                    glob = True
            if loads:
                t2, g2 = self.net([], unknown_mods=sorted(loads))
                tests |= t2
                glob = glob or g2
            setattr(self, key, (tests, glob))
        return getattr(self, key)

    def pool_tests(self):
        """Tests that may have handed work to a process pool at baseline. Code a pool worker runs is not recorded, so
        the users of a name found by the recording miss a test whose only call of that code happened in a worker;
        but the test itself executed, in its own process, the repository code that submitted the work. That code
        is taken to be: a function of a repository file that uses a name the file imports from a process-pool
        library (POOL_LIBS), or a method of a class whose definition uses such a name (a subclass or wrapper of the
        library's pool). Executions at session start and after the last test are left out (no test runs then; a
        pool created there is used by tests through code that runs in the tests)."""
        r = getattr(self, "_pool", None)
        if r is None:
            def is_pool(mod):
                mod = str(mod)
                return any(mod == L or mod.startswith(L + ".") or L.startswith(mod + ".") for L in POOL_LIBS)
            tests, loads, glob, files = set(), set(), False, []
            for rp, sm in sorted(self.B["summ"].items()):
                names = {n for n, al in (sm.get("aliases") or {}).items()
                         if any(a and len(a) > 1 and is_pool(a[1]) for a in al)}
                if not names:
                    continue
                keys = {"%s\0%s" % (sm["mod"], n) for n in names}
                uses = sm.get("uses") or {}
                classes = set()
                for k, st in enumerate(sm.get("stmts") or ()):
                    if keys & set(uses.get("#%d" % k, ())):
                        lo, hi = st["lines"]
                        classes |= {c[0] for c in sm.get("classes") or () if lo <= c[1] <= hi}
                hit = False
                for b in sm.get("blocks") or ():
                    bid = "%s@%d" % (b[0], b[1])
                    if not (keys & set(uses.get(bid, ())) or b[0].split(".")[0] in classes):
                        continue
                    hit = True
                    for c in self.block_evidence(rp, bid):
                        if self.ctx[c] in ("s:", "e:"):
                            continue
                        k, v = self.expand(c)
                        if k == "tests":
                            tests |= v
                        elif k == "load":
                            loads.add(v)
                        else:
                            glob = True
                if hit:
                    files.append(rp)
            if loads:
                t2, g2 = self.net([], unknown_mods=sorted(loads))
                tests |= t2
                glob = glob or g2
            r = self._pool = (tests, glob, files)
        return r

    def _named_by_build(self, path, tools):
        """Could a build file read by one of `tools` name `path` as an input (conservative: substring matches)?"""
        names = {"setup.py"}
        for t in tools:
            names |= set(BUILD_TOOL_FILES.get(t, ()))
        for f in self.B.get("tracked", ()):
            b = posixpath.basename(f)
            if b not in names and not (b.endswith(".cmake") and "CMakeLists.txt" in names):
                continue
            txt = self.read_new(f) or self.read_old(f) or ""
            if BUILD_GLOB.search(txt):
                return True
            d = posixpath.dirname(f)
            if d and not path.startswith(d + "/"):
                rel = path
            else:
                rel = path[len(d) + 1:] if d else path
            parts = rel.split("/")
            for i in range(len(parts)):
                if "/".join(parts[i:]) in txt:
                    return True
        return False

    def referenced_by_config(self, path):
        """Is the file named in pytest/packaging configuration, a conftest or the pytest arguments?"""
        base = posixpath.basename(path)
        if not base:
            return True
        if any(base in str(a) for a in (self.B["meta"].get("pytest_cmd") or [])):
            return True
        for f in self.B.get("tracked", ()):
            if self.match["refs"](f) or f == self.B.get("inifile"):
                txt = self.read_old(f)
                if txt is None or base in txt:
                    return True
        return False

    def _file_ctxs(self, main, cold, key):
        """Contexts of a file access in both passes, without reads after the last test ("e:"): code that runs
        after every test has finished (session-finish hooks, report plugins) cannot change any test's outcome."""
        out = set(main.get(key, ())) | set(cold.get(key, ()))
        return sorted(c for c in out if self.ctx[c] != "e:")

    def data_evidence(self, path):
        tests, loads, glob = set(), set(), False
        ctxs = self._file_ctxs(self.B["opens"], self.opens_cold, path)
        for c in ctxs:
            k, v = self.expand(c)
            if k == "tests":
                tests |= v
            elif k == "load":
                loads.add(v)
            else:
                glob = True
        return tests, loads, glob, bool(ctxs) or bool(self.B["opens"].get(path))

    def add_state_file(self, R, path, have):
        extra = self.state_tests_file(path) - set(have)
        if extra:
            nfiles = len({self.B["tfile"][t] for t in extra})
            why = "no cold pass in this baseline" if not self.cold_ok else \
                "tests reading it differ between the main run and the cold pass"
            R.reason(path, "cross-test-state-file", "file read: %s (%d test file%s)" % (why, nfiles, "s" if nfiles > 1 else ""),
                     extra)

    def list_evidence(self, path):
        tests, loads, glob, any_ = set(), set(), False, False
        d = posixpath.dirname(path) or "."
        for c in self._file_ctxs(self.B["lists"], self.lists_cold, d):
            any_ = True
            k, v = self.expand(c)
            if k == "tests":
                tests |= v
            elif k == "load":
                loads.add(v)
            else:
                glob = True
        return tests, loads, glob, any_ or bool(self.B["lists"].get(d))

    def noncode(self, R, status, path, cls="noncode"):
        tests, loads, glob, opened = self.data_evidence(path)
        if status in ("A", "D"):
            t2, l2, g2, listed = self.list_evidence(path)
        else:
            t2, l2, g2, listed = set(), set(), False, False
        R.ev(path, "read-changed-file", "", tests, "opened by these tests at baseline")
        R.ev(path, "listed-changed-dir", "", t2, "its directory was listed by these tests")
        self.add_state_file(R, path, tests | t2)
        for v in sorted(loads | l2):
            ts, g = self.net([], unknown_mods=[v])
            R.reason(path, "read-changed-file-at-import", "read while importing %s" % v, ts)
            if g:
                R.run_all = True
        if glob or g2:
            R.reason(path, "global-config", "read at session start", ())
            R.run_all = True
        if opened or listed:
            R.changed.append({"path": path, "class": cls})
            return
        if self.match["docs"](path) or self.match["ci"](path):
            R.changed.append({"path": path, "class": "ignored"})
            return
        if status == "M" and not self.referenced_by_config(path):
            # Its content can reach a test only by being read; nothing in the pytest process read it at baseline and
            # a modification does not change whether it is read (existence changes - added/deleted files - can be
            # seen through os.stat, which the recorder cannot see, so those still run everything). Programs started
            # by tests are not recorded: their tests are selected.
            ts, g = self.spawn_tests(path)
            R.reason(path, "unread-file", "modified non-code file nothing read at baseline: tests that start programs",
                     ts)
            R.run_all |= g
            R.changed.append({"path": path, "class": cls})
            return
        R.reason(path, "unknown-file", "non-code file no test read at baseline%s" % (
            "" if status == "M" else " (added or deleted: existence checks are not recorded)"), ())
        R.run_all = True
        R.changed.append({"path": path, "class": cls})

    # ------------------------------------------------------------------ compiled sources
    def _dotted(self, path):
        """Module name a compiled source builds, by the import roots of the recording ("pkg/sub/_x.pyx" ->
        "pkg.sub._x"); Cython requires the module name to match the file path, C/Rust sources usually follow it."""
        gen = compiled.generated_name(path)
        d, b = posixpath.split(gen)
        st = posixpath.join(d, b.split(".", 1)[0]) if d else b.split(".", 1)[0]
        for r in sorted(self.B.get("roots") or [""], key=lambda r: (-len(r), r)):
            if r == "" or st == r or st.startswith(r + "/"):
                rest = st[len(r) + 1:] if r else st
                if rest and all(p.isidentifier() for p in rest.split("/")):
                    return rest.replace("/", ".")
        return st.replace("/", ".")

    def _compiled_index(self):
        """Compiled sources of the tree (base and working tree) and who refers to whom."""
        if getattr(self, "_cidx", None) is not None:
            return self._cidx
        files = sorted({f for f in self.B.get("tracked", ()) if compiled.is_compiled(f)}
                       | {p for st, p in self._changes if compiled.is_compiled(p)})
        mod_of, providers, by_base, refs = {}, {}, {}, {}
        changed = {p for st, p in self._changes}
        for f in files:
            m = self._dotted(f)
            mod_of[f] = m
            if compiled.effective_ext(f) in (".pyx", ".pxd"):
                providers.setdefault(m, set()).add(f)
            by_base.setdefault(posixpath.basename(compiled.generated_name(f)), set()).add(f)
            by_base.setdefault(posixpath.basename(f), set()).add(f)
            texts = []
            if f in changed:
                texts += [t for t in (self.read_old(f), self.read_new(f)) if t is not None]
            else:
                t = self.read_new(f)
                texts.append(t if t is not None else (self.read_old(f) or ""))
            r = set()
            for t in texts:
                r |= compiled.references(f, t, m)
            refs[f] = r
        dependents = {}
        for f, r in refs.items():
            for kind, v in r:
                if kind == "mod":
                    targets = providers.get(v, ())
                elif kind == "file":
                    targets = by_base.get(v, ())
                elif kind == "rsmod":
                    targets = by_base.get(v + ".rs", ())
                else:
                    targets = by_base.get(v + ".f90", set()) | by_base.get(v + ".f", set())
                for t in targets:
                    if t != f:
                        dependents.setdefault(t, set()).add(f)
        # a .pxd declares its own .pyx (Cython reads it when compiling the module)
        for m, fs in providers.items():
            pxd = [f for f in fs if compiled.effective_ext(f) == ".pxd"]
            pyx = [f for f in fs if compiled.effective_ext(f) == ".pyx"]
            for a in pxd:
                for b in pyx:
                    dependents.setdefault(a, set()).add(b)
        self._cidx = {"files": files, "mod_of": mod_of, "dependents": dependents, "refs": refs}
        return self._cidx

    def _build_files_mentioning(self, base):
        out = []
        for f in self.B.get("tracked", ()):
            if posixpath.basename(f) in compiled.BUILD_FILES:
                txt = self.read_new(f) or self.read_old(f) or ""
                if base in txt:
                    out.append(f)
        return out

    def _ext_modules_for(self, f, idx):
        """Extension modules (names loaded at baseline) a compiled source is part of."""
        ext = self.B.get("ext_modules") or {}
        m = idx["mod_of"][f]
        e = compiled.effective_ext(f)
        if m in ext:
            return {m}
        if e == ".pyx":
            st = m.rsplit(".", 1)[-1]
            return {n for n in ext if n.rsplit(".", 1)[-1] == st}
        if e not in compiled.CYTHON:
            out = set()
            for bf in self._build_files_mentioning(posixpath.basename(compiled.generated_name(f))):
                d = posixpath.dirname(bf)
                pre = self._dotted(d + "/__x.py").rsplit(".", 1)[0] if d else ""
                for n, so in ext.items():
                    if not pre or n.startswith(pre + ".") or (so and so.startswith(d + "/")):
                        out.add(n)
            return out
        return set()

    def compiled_file(self, R, status, path):
        """A compiled source (Cython, C/C++, Fortran, Rust, ...). Policy (README "Compiled sources"): the change
        reaches tests only through the extension modules built from the file and from every compiled source that
        includes or cimports it. Cython changes confined to function definitions select the users of those modules'
        names (like a function-body change whose callers are known only statically); every other change selects
        every test that can import those modules; a file linked to no extension module the baseline loaded selects
        the tests that start programs (only a program can have loaded it)."""
        idx = self._compiled_index()
        old = self.read_old(path) if status != "A" else None
        new = self.read_new(path) if status != "D" else None
        e = compiled.effective_ext(path)
        templ = compiled.generated_name(path) != path
        names_mode = False
        doc_changed = False
        if e == ".pyx" and status == "M" and not templ and old is not None and new is not None:
            d = compiled.diff(old, new)
            if d["noop"]:
                R.changed.append({"path": path, "class": "noop"})
                return
            names_mode = d["module_same"] and not d["init_calls_local"]
            doc_changed = bool(d["docs"])
        # closure: this file and every compiled source that (transitively) cimports/includes it
        seen = {path}
        work = [path]
        while work:
            x = work.pop()
            for y in sorted(idx["dependents"].get(x, ())):
                if y not in seen:
                    seen.add(y)
                    work.append(y)
        mods = {}
        unmapped = []
        for f in sorted(seen):
            ms = self._ext_modules_for(f, idx)
            if not ms and compiled.effective_ext(f) == ".pyx":
                unmapped.append(f)
            for m in ms:
                # a dependent's own module code runs the changed function at initialisation only if its module
                # level calls something: then its import-time state may change too
                own = names_mode
                if own and f != path:
                    t = self.read_new(f) or self.read_old(f) or ""
                    st = compiled.structure(t)
                    own = not compiled.init_calls(st, st["local"] | st["cimported"])
                mods[m] = mods.get(m, True) and own
        R.changed.append({"path": path, "class": "source"})   # compiled source (front end: code)
        if not mods:
            linked = bool(unmapped) or len(seen) > 1 or bool(
                self._build_files_mentioning(posixpath.basename(compiled.generated_name(path))))
            if not linked and e not in compiled.CYTHON:
                R.changed.pop()
                return self.noncode(R, status, path)
            ts, g = self.spawn_tests(path)
            if not ts and not g:
                # nothing to select: the mapping to extension modules may be what failed (top-level extension
                # modules, shared sources named by a build file elsewhere) - run everything (review R9)
                R.reason(path, "compiled-unloaded", "compiled source of no extension module loaded at baseline "
                         "(%s) and no test started a program: run everything" % (", ".join(unmapped[:3]) or
                                                                                  "no module found"), ())
                R.run_all = True
                return
            R.reason(path, "compiled-unloaded", "compiled source of no extension module loaded at baseline "
                     "(%s): tests that start programs" % (", ".join(unmapped[:3]) or "no module found"), ts)
            R.run_all |= g
            return
        for m in sorted(mods):
            rp = "ext:" + m
            if mods[m]:
                names = set(self._ext_names(m)) | {"*"}
                ts, g = self.net([(rp, names)])
                # the module's code can also run in other processes: process-pool workers and started programs
                pt, pg, pf = self.pool_tests()
                st, sg = self.spawn_tests(path, runs_code=True)
                ts, g = set(ts) | pt | st, g or pg or sg
                R.reason(path, "compiled-names", "function bodies of compiled code changed: users of the names of "
                         "extension module %s, tests that used process pools (%d files) or started programs" % (
                             m, len(pf)), ts)
            else:
                ts, g = self.reach(rp)
                why = "template" if templ else ("declarations or module-level code" if e == ".pyx" else
                                                "%s source" % (e or "compiled"))
                R.reason(path, "compiled-module", "%s changed: every test that can import extension module %s" % (
                    why, m), ts)
            R.run_all |= g
        if doc_changed:
            ts = set()
            for rp, site in self.doc_readers():
                if site.startswith("#"):
                    continue
                t2, l2, g2 = self.ev_tests(rp, site)
                ts |= t2
            R.reason(path, "compiled-names", "docstring in compiled code changed: tests that executed code reading "
                     "docstrings", ts)

    def _ext_names(self, m):
        if getattr(self, "_names_by_mod", None) is None:
            d = {}
            for k in self.B["users"]:
                mm, _, n = k.partition("\0")
                d.setdefault(mm, set()).add(n)
            self._names_by_mod = d
        return sorted(n for n in self._names_by_mod.get(m, ()) if not n.startswith("*") or n == "*")

    # ------------------------------------------------------------------ configuration files
    def config_file(self, R, status, path):
        base = posixpath.basename(path)
        safe = False
        detail = "project/pytest/dependency configuration"
        if base == "pyproject.toml" and status == "M" and tomllib is not None:
            keys = self.toml_changed_keys(path)
            if keys is not None:
                risky = [k for k in keys if any(k == r or k.startswith(r + ".") for r in PYPROJECT_RISKY)
                         and not any(k == s or k.startswith(s + ".") for s in PYPROJECT_SAFE_PROJECT)]
                safe = not risky
                detail = "changed tables: %s" % ", ".join(sorted(keys)[:8])
        elif base in ("setup.cfg", "tox.ini") and status == "M":
            secs = self.ini_changed_sections(path)
            if secs is not None:
                risky = [s for s in secs if s in ("tool:pytest", "pytest") or s.startswith("options")
                         or (base == "setup.cfg" and s == "metadata")]
                safe = not risky
                detail = "changed sections: %s" % ", ".join(sorted(secs)[:8])
        if safe:
            # only tests that read the file (outside pytest's own start-up) can see the change
            tests, loads, glob, opened = self.data_evidence(path)
            R.ev(path, "read-changed-file", "", tests, "opened by these tests at baseline")
            self.add_state_file(R, path, tests)
            for v in sorted(loads):
                ts, g = self.net([], unknown_mods=[v])
                R.reason(path, "read-changed-file-at-import", "read while importing %s" % v, ts)
                if g:
                    R.run_all = True
            R.changed.append({"path": path, "class": "config"})
            return
        R.reason(path, "global-config", detail, ())
        R.run_all = True
        R.changed.append({"path": path, "class": "config"})

    def toml_changed_keys(self, path):
        old, new = self.read_old(path), self.read_new(path)
        if old is None or new is None:
            return None
        try:
            a, b = tomllib.loads(old), tomllib.loads(new)
        except Exception:
            return None
        keys = set()

        def cmp(x, y, pre, depth):
            if x == y:
                return
            if depth >= 2 or not isinstance(x, dict) or not isinstance(y, dict):
                keys.add(pre)
                return
            for k in set(x) | set(y):
                cmp(x.get(k), y.get(k), (pre + "." if pre else "") + k, depth + 1)

        cmp(a, b, "", 0)
        return keys

    def ini_changed_sections(self, path):
        old, new = self.read_old(path), self.read_new(path)
        if old is None or new is None:
            return None
        try:
            a, b = configparser.RawConfigParser(), configparser.RawConfigParser()
            a.read_string(old)
            b.read_string(new)
        except Exception:
            return None
        secs = set()
        for s in set(a.sections()) | set(b.sections()):
            da = dict(a.items(s)) if a.has_section(s) else None
            db = dict(b.items(s)) if b.has_section(s) else None
            if da != db:
                secs.add(s)
        return secs

    # ------------------------------------------------------------------ python files
    def is_test_path(self, path):
        """Would pytest collect this new file as a test module?"""
        pats = self.B["ini"].get("python_files") or ["test_*.py", "*_test.py"]
        base = posixpath.basename(path)
        if not any(fnmatch.fnmatch(base, p) for p in pats):
            return False
        args = self.B.get("args") or ["."]
        roots = []
        for a in args:
            a = a.split("::")[0]
            try:
                rp = os.path.relpath(os.path.join(self.arena, a), self.arena).replace(os.sep, "/")
            except ValueError:
                continue
            roots.append("" if rp == "." else rp)
        return any(r == "" or path == r or path.startswith(r + "/") for r in roots)

    def python_file(self, R, status, path, old, new):
        d = static.diff_module(old, new)
        cls = "test" if (self.is_test_module(path) or (status == "A" and self.is_test_path(path))) else "source"
        if d["noop"]:
            R.changed.append({"path": path, "class": "noop"})
            return
        # data evidence: tests that opened the file as data (e.g. test data written in Python), and for added or
        # deleted files the tests that listed its directory
        tests, loads, glob, opened = self.data_evidence(path)
        R.ev(path, "read-changed-file", "", tests, "opened as data at baseline")
        self.add_state_file(R, path, tests)
        if status in ("A", "D"):
            t2, l2, g2, listed = self.list_evidence(path)
            R.ev(path, "listed-changed-dir", "", t2, "its directory was listed by these tests")
            loads = set(loads) | set(l2)
            glob = glob or g2
        for v in sorted(loads):
            ts, g = self.net([], unknown_mods=[v])
            R.reason(path, "read-changed-file-at-import", "read while importing %s" % v, ts)
            R.run_all |= g
        if glob:
            R.reason(path, "global-config", "read at session start", ())
            R.run_all = True
        if d["syntax_error"] == "new":
            ts, g = self.reach(path)
            R.reason(path, "load-level", "the new version does not parse: everything that imports it", ts)
            if g:
                R.run_all = True
            if cls == "test":
                R.whole_files.add(path)
            R.changed.append({"path": path, "class": cls})
            return
        if status == "A":
            return self.new_python_file(R, path, new, cls)
        if status == "D":
            ts, g = self.reach(path)
            R.ev(path, "test-file", "", self.by_file.get(path, ()), "deleted test module")
            R.reason(path, "unresolved-name", "module deleted: everything that imports it", ts)
            if g:
                R.run_all = True
            R.changed.append({"path": path, "class": cls})
            return
        if self.is_conftest(path):
            self.conftest_change(R, path, old, new, d)
            R.changed.append({"path": path, "class": "test"})
            return
        if cls == "test":
            self.test_module_change(R, path, old, new, d)
        else:
            self.source_change(R, path, old, new, d)
        R.changed.append({"path": path, "class": cls})

    def new_python_file(self, R, path, new, cls):
        base = posixpath.basename(path)
        if base == "conftest.py":
            R.reason(path, "new-file", "new conftest.py: every test in its directory", self.tests_under(
                posixpath.dirname(path)))
            R.changed.append({"path": path, "class": "test"})
            return
        if cls == "test":
            R.whole_files.add(path)
            R.changed.append({"path": path, "class": "test"})
            return
        if base == "__init__.py":
            dirp = posixpath.dirname(path)
            ts = self.tests_under(dirp)
            glob_any = False
            for rp in self.summ:
                if rp.startswith(dirp + "/"):
                    t2, g = self.reach(rp)
                    ts |= t2
                    glob_any = glob_any or g
            R.reason(path, "new-file", "new package marker changes module names and imports below it", ts)
            R.run_all |= glob_any
            R.changed.append({"path": path, "class": "source"})
            return
        # a new module matters only through modules that import it (those are changed too), or through dynamic
        # discovery (its directory was listed at baseline)
        t2, l2, g2, listed = self.list_evidence(path)
        ts = set(t2)
        for v in sorted(l2):
            t3, g = self.net([], unknown_mods=[v])
            ts |= t3
            g2 = g2 or g
        R.reason(path, "new-file", "new module; directory listed at baseline: %s" % listed, ts)
        R.run_all |= g2
        R.changed.append({"path": path, "class": "source"})

    def _new_summary(self, path, new):
        known = set(self.mod2file)
        m = self.modnames.get(path) or path[:-3].replace("/", ".")
        return static.summarize(new, path, m, path.endswith("__init__.py"), known)

    def _stmt_effects(self, s, idxs):
        """binds/muts/callee-mutations/ext for load-level statements of a summary."""
        names, objs, ext = set(), set(), False
        if s is None:
            return names, objs, True
        for i in idxs:
            site = "#%d" % i
            if i < len(s["stmts"]):
                names.update(s["stmts"][i]["binds"])
            for x in s["muts"].get(site, ()):
                objs.add(tuple(x.split("\0", 1)))
            for x in s["calls"].get(site, ()):
                objs |= self.callee_mutations(*x.split("\0", 1))
            if site in s["ext"]:
                ext = True
        return names, objs, ext

    def source_change(self, R, path, old, new, d, scope_tests=None):
        """Changed module (source or test helper)."""
        s_old = self.summ.get(path)
        mod = self.modnames.get(path)
        # ---- function bodies
        for bid in d["bodies"]:
            self.body_change(R, path, bid, s_old)
        # ---- headers of functions/methods (decorators, signature, defaults, docstring)
        seeds = set()
        for h in d["heads"]:
            if h["doc_only"]:
                self.doc_change(R, path, h, source=True)
                continue
            if h["cls"] is None and "<locals>" in h["name"]:
                continue  # nested function: its header is part of the enclosing body (already handled)
            ev = self.ev_tests(path, h["bid"])
            R.ev(path, "executed-block", h["name"], ev[0], "function header")
            self.add_state(R, path, h["bid"], ev[0])
            seeds.add(h["top"])
            if ev[1]:
                pend = ev[1]
                ts, g = self.net([], unknown_mods=sorted(pend))
                R.reason(path, "load-level", "function header of %s runs at import" % h["name"], ts)
                R.run_all |= g
        load_changed = bool(d["load"]) or bool(seeds)
        if not load_changed:
            return
        s_new = self._new_summary(path, new)
        names = set(seeds)
        objs = set()
        ext = False
        unresolved = []
        for ch in d["load"]:
            n1, o1, e1 = self._stmt_effects(s_old, ch["old"])
            n2, o2, e2 = self._stmt_effects(s_new, ch["new"])
            if ch.get("imports_only"):
                n1, n2 = set(), set()  # import lines: only the names whose target changed (diff_module)
            names |= n1 | n2 | set(ch["binds"])
            objs |= o1 | o2
            ext = ext or e1 or e2
            if "*" in ch["binds"]:
                # changed star import: the names it brings in
                for st in (s_old, s_new):
                    for t in (st or {}).get("stars", ()):
                        trp = self.mod2file.get(t)
                        ex = self.exported(trp) if trp else None
                        if ex is None:
                            unresolved.append("star import of %s with unknown names" % t)
                        else:
                            names |= ex
            if "__all__" in ch["binds"]:
                a = (s_old or {}).get("all")
                b = (s_new or {}).get("all")
                if a == "dyn" or b == "dyn":
                    unresolved.append("__all__ is computed")
                else:
                    names |= set(a or ()) ^ set(b or ())
        names.discard("*")
        if (s_old and s_old["dynbind"]) or (s_new and s_new["dynbind"]):
            unresolved.append("module binds names dynamically (globals()/setattr/exec)")
        if ext:
            unresolved.append("load-level code changes interpreter-wide state")
        if path in self.plugins:
            R.reason(path, "load-level", "load-level change in a pytest plugin module", ())
            R.run_all = True
            return
        if unresolved:
            ts, g = self.reach(path)
            R.reason(path, "unresolved-name", "; ".join(sorted(set(unresolved))), ts)
            R.run_all |= g
            return
        seeds_l = [(path, names | {o[1] for o in objs if o[0] == mod})]
        extra = sorted(o for o in objs if o[0] != mod)
        # Resolved names: the users of the changed bindings are found through the users index (functions of this
        # module that read a name are users like any other). Tests that merely executed other code of the module
        # cannot observe the change unless the module accesses its namespace dynamically (wildcard self-use).
        self_wild = any(path == u for u, _ in self.B["users"].get("%s\0*" % mod, ()))
        ts, g = self.net(seeds_l + [(self.mod2file[o[0]], {o[1]}) for o in extra if o[0] in self.mod2file],
                         include_self=self_wild)
        detail = "names: %s" % ", ".join(sorted(names)[:12]) + (" ..." if len(names) > 12 else "")
        if extra:
            detail += "; mutates: %s" % ", ".join("%s.%s" % o for o in extra[:6])
        R.reason(path, "load-level", detail, ts)
        R.run_all |= g
        snt = self.sentinel(path)
        if snt is not None and snt not in ts and snt not in R.precise:
            R.reason(path, "load-level", "import check: %s loads the module" % snt, {snt})

    def doc_readers(self):
        if getattr(self, "_docr", None) is None:
            self._docr = sorted((rp, site) for rp, s in self.summ.items() for site in s.get("docsites", ()))
        return self._docr

    BENIGN_DECORATORS = ("staticmethod", "classmethod", "property", "functools.wraps", "functools.cache",
                         "functools.lru_cache", "functools.cached_property", "functools.total_ordering",
                         "functools.singledispatch", "functools.singledispatchmethod", "abc.abstractmethod",
                         "abc.abstractproperty", "abc.abstractclassmethod", "abc.abstractstaticmethod",
                         "typing.overload", "typing.final", "typing.override", "typing.no_type_check",
                         "typing_extensions.overload", "typing_extensions.final", "typing_extensions.override",
                         "contextlib.contextmanager", "contextlib.asynccontextmanager", "dataclasses.dataclass",
                         "enum.unique", "pytest.fixture", "pytest.mark", "unittest.skip", "unittest.skipIf",
                         "unittest.skipUnless", "unittest.expectedFailure", "warnings.deprecated",
                         "typing_extensions.deprecated")

    def _unknown_decorators(self, path, decos):
        """Decorators (of the function or its enclosing classes) that may read the docstring unseen: those from
        outside the repository other than a fixed list of standard ones that at most copy it (functools.wraps
        and friends). Decorators defined in the repository are recorded code: if they read docstrings while the
        module is imported, the recording shows it (see doc_change)."""
        s = self.summ.get(path) or {}
        al = s.get("aliases", {})
        binds = set(s.get("binds", ()))
        out = []
        for d in decos:
            if d == "?":
                out.append(d)
                continue
            parts = d.split(".")
            if parts[-1] in ("setter", "getter", "deleter") and len(parts) > 1:
                continue
            first = parts[0]
            tg = al.get(first)
            full = None
            repo = False
            if tg:
                for t in tg:
                    t = tuple(t)
                    if t[0] == "mod":
                        cand = ".".join([t[1]] + parts[1:])
                        repo = repo or t[1] in self.mod2file
                    else:
                        cand = ".".join([t[1], t[2]] + parts[1:])
                        repo = repo or t[1] in self.mod2file
                    full = full or cand
            else:
                full = d
            if repo:
                continue
            if full and any(full == b or full.startswith(b + ".") for b in self.BENIGN_DECORATORS):
                continue
            out.append(d)
        return out

    def _module_loaded(self, rp):
        """Did any process of the baseline import module rp (so that its load-level code ran)?"""
        return rp in self.B["loads"] or rp in self.B["dimports"] or self.is_test_module(rp) or self.is_conftest(rp)

    def load_reach(self, path, top):
        """Modules whose import-time code can obtain the object `top` of module `path`: load-level users of the name
        (following re-exports and star imports), modules during whose import a function using the name ran, and
        dynamic users (see _dyn_users). Used to decide whether a docstring reader that ran at import time could
        have seen a changed docstring."""
        memo = self.__dict__.setdefault("_lreach", {})
        key = (path, top)
        if key in memo:
            return memo[key]
        res = set()
        m0 = self.modnames.get(path)
        queue = [(m0, top)] if m0 else []
        done = set(queue)
        while queue:
            m, n = queue.pop()
            users = list(self.B["users"].get("%s\0%s" % (m, n), ())) + list(self.B["users"].get("%s\0*" % m, ()))
            rp = self.mod2file.get(m)
            users += self._dyn_users_at_load(m, rp)
            if rp is not None:
                ex = self.exported(rp)
                if ex is None or n in ex:
                    for urp, site in self.B["users"].get("%s\0*star*" % m, ()):
                        um = self.modnames.get(urp)
                        res.add(urp)
                        if um and (um, n) not in done:
                            done.add((um, n))
                            queue.append((um, n))
            for urp, site in users:
                if site.startswith("#"):
                    res.add(urp)
                    s = self.summ.get(urp)
                    um = self.modnames.get(urp)
                    if s is None or um is None:
                        continue
                    i = int(site[1:])
                    if i >= len(s["stmts"]):
                        continue
                    binds = s["stmts"][i]["binds"]
                    fr = s["stmts"][i].get("from")
                    if fr is not None:
                        binds = [loc for loc, bm, bn in fr if bm == m and bn in (n, "*")]
                    for b in binds:
                        if b != "*" and (um, b) not in done:
                            done.add((um, b))
                            queue.append((um, b))
                else:
                    for c in self.block_evidence(urp, site):
                        k, v = self.expand(c)
                        if k == "load":
                            res.add(v)
                        elif k == "global":
                            res.add("<session>")
        memo[key] = res
        return res

    def doc_change(self, R, path, h, source=False):
        """Only a docstring changed. Python exposes it only as the function's __doc__ (inspect.getdoc, pydoc and
        doctest build on it). Selected: tests that executed the function; tests that executed code reading
        docstrings; the file's own tests and doctest items. Code that reads docstrings while modules are imported
        (decorators, doc builders) can only reach this function object through its name - in its own module or in
        a module whose import-time code uses the name - and stores what it derives in the object bound to that
        name, so the users of the name are added (the same is done for every decorated function, because a
        decorator from outside the repository may read the docstring unseen)."""
        if h["bid"] is not None:
            t, _l, _g = self.ev_tests(path, h["bid"])
            R.ev(path, "executed-block", h["name"], t, "docstring")
            self.add_state(R, path, h["bid"], t)
        ts = set(self.by_file.get(path, ()))
        at_load = []
        reach = None
        for rp, site in self.doc_readers():
            if site.startswith("#"):
                if self.is_test_module(rp):
                    ts |= set(self.by_file.get(rp, ()))
                elif self.is_conftest(rp):
                    ts |= self.conftest_scope(rp)
                elif self._module_loaded(rp):
                    # a load-level reader sees this function object only if its module is this one or obtains the
                    # object at import time (DEV_NOTES "Phase 3": docstring rule)
                    if reach is None:
                        reach = self.load_reach(path, h["top"])
                    if rp == path or rp in reach:
                        at_load.append(rp)
                continue
            t2, l2, g2 = self.ev_tests(rp, site)
            ts |= t2
            if g2:
                at_load.append("session start")
            if l2:
                if reach is None:
                    reach = self.load_reach(path, h["top"])
                at_load += [v for v in sorted(l2) if v == path or v in reach]
        if source and path in self.B["collected_files"]:   # collected source module: doctest items may change
            R.whole_files.add(path)
        glob = False
        decos = h.get("decos")
        unknown_decos = self._unknown_decorators(path, decos) if decos is not None else (["?"] if h["decorated"]
                                                                                          else [])
        # Code outside the repository can read the docstring at test time without anything recorded (cmd.Cmd help,
        # pydantic schemas, click, numpydoc): the users of the name are always added (review R3).
        if True:
            mod = self.modnames.get(path)
            self_wild = any(path == u for u, _ in self.B["users"].get("%s\0*" % mod, ()))
            t4, glob = self.net([(path, {h["top"]})], include_self=self_wild)
            ts |= t4
        why = ""
        if at_load:
            why = "; read while importing %s: users of %s" % (", ".join(sorted(set(at_load))[:3]), h["top"])
        elif unknown_decos:
            why = "; decorators %s: users of %s" % (", ".join(unknown_decos[:3]), h["top"])
        else:
            why = "; code outside the repository may read it: users of %s" % h["top"]
        R.reason(path, "load-level", "docstring of %s: code that reads docstrings%s" % (h["name"], why), ts)
        R.run_all |= glob

    def add_state(self, R, path, bid, have):
        """Safety group for cross-test state at one block (see _state_widen)."""
        extra = self.state_tests(path, bid) - set(have)
        if extra:
            qn = bid.rsplit("@", 1)[0] if "@" in bid else bid
            nfiles = len({self.B["tfile"][t] for t in extra})
            why = "no cold pass in this baseline" if not self.cold_ok else \
                "tests executing it differ between the main run and the cold pass"
            R.reason(path, "cross-test-state", "%s: %s (%d test file%s)" % (qn, why, nfiles, "s" if nfiles > 1 else ""),
                     extra)

    def ev_tests(self, path, bid):
        """Expanded evidence of one block: (tests, source modules whose import ran it, global?)"""
        t, l, g = self._evx(path, bid)
        return set(t), set(l), g

    def _block_info(self, s, bid):
        if s is None:
            return None
        for b in s["blocks"]:
            if "%s@%d" % (b[0], b[1]) == bid:
                return b
        return None

    def body_change(self, R, path, bid, s_old):
        tests, loads, glob = self.ev_tests(path, bid)
        R.ev(path, "executed-block", bid.rsplit("@", 1)[0], tests)
        self.add_state(R, path, bid, tests)
        qn = bid.rsplit("@", 1)[0]
        if glob:
            if self.is_conftest(path):
                R.reason(path, "load-level", "%s runs outside tests (session hooks)" % qn, self.conftest_scope(path))
            else:
                R.reason(path, "load-level", "%s runs at session start" % qn, ())
                R.run_all = True
        if loads:
            ts, g = self.net([], unknown_mods=sorted(loads))
            R.reason(path, "load-level", "%s runs while importing %s" % (qn, ", ".join(sorted(loads)[:4])), ts)
            R.run_all |= g
        if not tests and not loads and not glob:
            self.uncovered(R, path, bid, s_old)
        elif self._memoised(path, bid):
            top = qn.split(".")[0]
            ts, g = self.net([(path, {top})], include_self=False)
            R.reason(path, "uncovered", "%s is memoised: callers may not run its body" % qn, ts)
            R.run_all |= g

    def _memoised(self, path, bid):
        src = self.read_old(path)
        tree = static.parse(src) if src else None
        if tree is None:
            return False
        line = int(bid.rsplit("@", 1)[1])
        import ast
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and static.first_line(n) == line:
                for dec in n.decorator_list:
                    f = dec.func if isinstance(dec, ast.Call) else dec
                    nm = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                    if nm in MEMO_DECORATORS:
                        return True
        return False

    def uncovered(self, R, path, bid, s_old):
        """A changed block no test executed at baseline: tests that executed the enclosing function, else the tight
        net of the module's name that contains it."""
        qn = bid.rsplit("@", 1)[0]
        parts = qn.split(".")
        if "<locals>" in parts and s_old is not None:
            k = len(parts) - 1 - parts[::-1].index("<locals>")
            outer = ".".join(parts[:k])
            line = int(bid.rsplit("@", 1)[1])
            for b in s_old["blocks"]:
                if b[0] == outer and b[1] <= line <= b[3]:
                    t, l, g = self.ev_tests(path, "%s@%d" % (b[0], b[1]))
                    if t or l or g:
                        R.reason(path, "uncovered", "%s not executed at baseline; enclosing %s" % (qn, outer),
                                 t | self.state_tests(path, "%s@%d" % (b[0], b[1])))
                        if l:
                            ts, gg = self.net([], unknown_mods=sorted(l))
                            R.reason(path, "uncovered", "%s: enclosing function runs at import" % qn, ts)
                            R.run_all |= gg
                        R.run_all |= g
                        return
        top = parts[0]
        if self.is_test_module(path):
            R.reason(path, "uncovered", "%s not executed at baseline: whole test file" % qn,
                     set(self.by_file.get(path, ())))
            return
        if self.is_conftest(path):
            R.reason(path, "uncovered", "%s not executed at baseline: conftest scope" % qn, self.conftest_scope(path))
            return
        ts, g = self.net([(path, {top})])
        R.reason(path, "uncovered", "%s not executed at baseline; users of %s" % (qn, top), ts)
        R.run_all |= g

    # ------------------------------------------------------------------ test modules and conftest
    def _test_ids_for(self, path, qn):
        """Baseline node ids of the test function with qualified name qn in file path."""
        want = qn.replace(".", "::")
        out = set()
        for t in self.by_file.get(path, ()):
            rest = t.split("::", 1)[1] if "::" in t else ""
            if "[" in rest:
                rest = rest[:rest.index("[")]
            if rest == want:
                out.add(t)
        return out

    def test_module_change(self, R, path, old, new, d):
        for bid in d["bodies"]:
            qn = bid.rsplit("@", 1)[0]
            ids = self._test_ids_for(path, qn)
            tests, loads, glob = self.ev_tests(path, bid)
            R.ev(path, "test-function", qn, ids)
            R.ev(path, "executed-block", qn, tests)
            self.add_state(R, path, bid, ids | tests)
            if loads:
                ts, g = self.net([], unknown_mods=sorted(loads))
                R.reason(path, "load-level", "%s runs while importing %s" % (qn, sorted(loads)[:3]), ts)
                R.run_all |= g
            if glob:
                R.reason(path, "load-level", "%s runs at session start" % qn, ())
                R.run_all = True
            if not ids and not tests and not loads and not glob:
                R.ev(path, "test-file", qn, self.by_file.get(path, ()), "changed test helper no test executed")
        for h in d["heads"]:
            if h["doc_only"]:
                self.doc_change(R, path, h)
        if d["load"] or [h for h in d["heads"] if not h["doc_only"] and not (h["cls"] is None and "<locals>" in h["name"])]:
            R.ev(path, "test-file", "", self.by_file.get(path, ()), "load-level change of the test module")
            R.whole_files.add(path)
            # other modules may import names from this test module
            s_old = self.summ.get(path)
            names = set()
            for ch in d["load"]:
                names |= set(ch["binds"])
            for h in d["heads"]:
                names.add(h["top"])
            names.discard("*")
            ts, g = self.net([(path, names)], include_self=False)
            ts -= set(self.by_file.get(path, ()))
            if ts:
                R.reason(path, "load-level", "names of a test module used elsewhere: %s" % sorted(names)[:8], ts)
            R.run_all |= g

    def conftest_change(self, R, path, old, new, d):
        scope = self.conftest_scope(path)
        s_old = self.summ.get(path)
        for bid in d["bodies"]:
            qn = bid.rsplit("@", 1)[0]
            tests, loads, glob = self.ev_tests(path, bid)
            R.ev(path, "executed-block", qn, tests)
            self.add_state(R, path, bid, tests)
            if glob or loads:
                R.reason(path, "load-level", "%s runs outside tests (hooks/import)" % qn, scope)
            if not tests and not loads and not glob:
                R.reason(path, "uncovered", "%s not executed at baseline: conftest scope" % qn, scope)
        for h in d["heads"]:
            if h["doc_only"]:
                self.doc_change(R, path, h)
        heads = [h for h in d["heads"] if not h["doc_only"] and not (h["cls"] is None and "<locals>" in h["name"])]
        if not d["load"] and not heads:
            return
        s_new = self._new_summary(path, new)
        fx_old = (s_old or {}).get("fixtures", {})
        fx_new = (s_new or {}).get("fixtures", {})
        names = set()
        for ch in d["load"]:
            names |= set(ch["binds"])
        for h in heads:
            names.add(h["top"])
        fixture_only = names and all(n in fx_old or n in fx_new for n in names)
        if fixture_only:
            want = {fx_old.get(n) for n in names} | {fx_new.get(n) for n in names}
            want.discard(None)
            ts = {t for t in scope if want & set(self.B["fixnames"].get(t, ()))}
            R.ev(path, "fixture-users", ", ".join(sorted(want)), ts, "tests that request the changed fixtures")
            return
        R.reason(path, "load-level", "conftest load-level change: every test in its directory", scope)


def select(arena, base_dir, base=None, ref=None, overrides=None, max_seconds=None):
    sel = Selector(arena, base_dir, base=base, ref=ref, overrides=overrides, max_seconds=max_seconds)
    return sel.run()


def no_baseline(arena, base_sha, ref, universe_dir, detail):
    """`run_all` with rule `no-baseline`; the universe comes from another recording of the store when one exists."""
    tests, dur = [], {}
    if universe_dir:
        try:
            B = load_baseline(universe_dir)
            tests, dur = list(B["tests"]), dict(B.get("duration") or {})
        except Exception:
            tests, dur = [], {}
    if not tests and arena:
        # No recording at all: the universe is approximated by the test files git knows (pytest's default
        # python_files patterns), listed as whole files. run_all is true, so the caller runs everything anyway.
        try:
            out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=arena,
                                 capture_output=True, text=True, timeout=60).stdout
            names = [p for p in out.split("\0") if p.endswith(".py")]
            tests = sorted(p for p in names if fnmatch.fnmatch(posixpath.basename(p), "test_*.py")
                           or fnmatch.fnmatch(posixpath.basename(p), "*_test.py"))
        except Exception:
            tests = []
    known = sorted(v for t, v in dur.items() if t in set(tests) and v and v > 0)
    fill = known[len(known) // 2] if known else 1.0
    missing = sum(1 for t in tests if not (dur.get(t) or 0) > 0)
    total = round(sum((dur.get(t) or 0) if (dur.get(t) or 0) > 0 else fill for t in tests), 3)
    return {"schema_version": 2, "engine": "pytest", "status": "ok",
            "base": {"commit": base_sha, "ref": ref}, "granularity": "tests", "run_all": True,
            "run_all_reasons": [{"path": "", "rule": "no-baseline", "detail": detail}],
            "selected": sorted(tests), "groups": [], "time": {"selected_s": total, "total_s": total, "share": 1.0, "estimated_tests": missing},
            "changed": [], "precise": [], "safety": sorted(tests),
            "safety_reasons": [{"path": "", "rule": "no-baseline", "detail": detail, "added": len(tests)}],
            "universe_from": os.path.basename(os.path.normpath(universe_dir)) if universe_dir else None}


def dumps(res):
    return json.dumps(res, sort_keys=False, indent=None, separators=(",", ":"))
