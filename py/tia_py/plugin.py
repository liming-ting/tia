"""Baseline recorder: a pytest plugin (stdlib + pytest only).

Loaded with ``-p tia_py.plugin``; it does nothing unless the environment variable ``TIA_PY_OUT`` names an output
directory.  It records, per *context*, which code objects of the repository started executing (function level
"blocks"), which repository files were opened and which repository directories were listed.

Contexts (strings):
  ``s:``             session start / anything outside the contexts below (pytest start-up, session hooks)
  ``t:<nodeid>``     one test: setup + call + teardown
  ``f:<key>``        set-up of a fixture whose scope is wider than "function" (shared by several tests)
  ``m:<relpath>``    collection of one test file (pytest File collector: importing it, generating its items)
  ``l:<relpath>``    execution of the body of a repository module while it is being imported

Mechanics: ``sys.monitoring`` PY_START/PY_RESUME events (Python >= 3.12; each code object reports once per context,
then the event is disabled until the next context switch), else ``sys.setprofile``.  Module loads are seen by wrapping
``importlib._bootstrap._load_unlocked`` and loaders' ``exec_module``.  File access is seen with an audit hook.
Works under pytest-xdist: every process writes its own ``raw-*.json``.
"""
import json
import os
import sys
import threading
import time

import pytest

OUT = os.environ.get("TIA_PY_OUT")
# cold pass (see _cold_* below): "0" = off; otherwise the number of file processes run at the same time
COLD = os.environ.get("TIA_PY_COLD", "0")
COLD_ONLY = os.environ.get("TIA_PY_COLD_ONLY") == "1"
_REC = None
# audit events that start another program (its file accesses are invisible to this process)
SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.startfile"})


def _norm_root(p):
    return os.path.realpath(p)


class Recorder:
    def __init__(self, root):
        self.root = root
        self.roots = {root + os.sep}
        alt = os.path.abspath(os.getcwd())
        if alt.startswith(root) or root.startswith(alt):
            pass
        ex = set()
        for p in {sys.prefix, sys.exec_prefix, getattr(sys, "base_prefix", sys.prefix),
                  getattr(sys, "base_exec_prefix", sys.exec_prefix)}:
            ex.add(os.path.realpath(p) + os.sep)
        self.excluded = tuple(sorted(ex))
        self.code_ids = {}      # id(code) -> index into self.codes, or -1 (not repository code)
        self.code_refs = []     # keep code objects alive so ids are never reused
        self.codes = []         # [relpath, co_firstlineno, co_qualname]
        self.file_cache = {}    # co_filename -> relpath | None
        self.contexts = {}
        self.ctx_name = "s:"
        self.cur = self.contexts.setdefault("s:", set())
        self.stack = []         # [(previous context, pushed context)]
        self.opens = {}         # ctx -> set(relpath)
        self.lists = {}         # ctx -> set(relpath of directory)
        self.loads = []         # [modname, relpath, parent ctx]
        self.imports = set()    # (ctx, modname) from importlib.import_module calls
        self.spawns = {}        # ctx -> set of event names (subprocesses started: they may read any file)
        self.ext_loads = []     # [modname, ctx] of compiled extension modules loaded
        self.lock = threading.RLock()
        self.active = True
        self.restart = None

    # ---------------------------------------------------------------- paths
    def rel(self, filename):
        r = self.file_cache.get(filename, 0)
        if r != 0:
            return r
        r = None
        if filename and not filename.startswith("<"):
            p = os.path.realpath(filename if os.path.isabs(filename) else os.path.join(self.root, filename))
            if p.startswith(self.root + os.sep) and not p.startswith(self.excluded):
                rp = p[len(self.root) + 1:]
                parts = rp.split(os.sep)
                if ".git" not in parts and "__pycache__" not in parts and "site-packages" not in parts:
                    r = rp.replace(os.sep, "/")
        self.file_cache[filename] = r
        return r

    def rel_access(self, path):
        """Relative path of a file/dir access inside the repository, or None (cheap pre-filter first)."""
        try:
            if isinstance(path, int) or path is None:
                return None
            path = os.fsdecode(os.fspath(path))
        except Exception:
            return None
        if not os.path.isabs(path):
            path = os.path.join(os.getcwd(), path)
        path = os.path.normpath(path)
        if not path.startswith(self.root + os.sep) and path != self.root:
            rp = os.path.realpath(path)
            if not rp.startswith(self.root + os.sep) and rp != self.root:
                return None
            path = rp
        if path.startswith(self.excluded):
            return None
        rp = "." if path == self.root else path[len(self.root) + 1:].replace(os.sep, "/")
        parts = rp.split("/")
        if ".git" in parts or "__pycache__" in parts:
            return None
        return rp

    # ---------------------------------------------------------------- code events
    def register(self, code):
        rp = self.rel(code.co_filename)
        self.code_refs.append(code)
        if rp is None:
            self.code_ids[id(code)] = -1
            return -1
        k = len(self.codes)
        self.codes.append([rp, code.co_firstlineno, getattr(code, "co_qualname", code.co_name)])
        self.code_ids[id(code)] = k
        return k

    def on_code(self, code, offset):
        k = self.code_ids.get(id(code))
        if k is None:
            with self.lock:
                k = self.code_ids.get(id(code))
                if k is None:
                    k = self.register(code)
        if k >= 0:
            self.cur.add(k)
        return self.DISABLE

    def on_profile(self, frame, event, arg):
        if event == "call":
            self.on_code(frame.f_code, 0)

    def start(self):
        mon = getattr(sys, "monitoring", None)
        if mon is not None:
            tool = None
            for i in (4, 3, 2, 0, 1, 5):
                if mon.get_tool(i) is None:
                    tool = i
                    break
            if tool is not None:
                mon.use_tool_id(tool, "tia_py")
                E = mon.events
                self.DISABLE = mon.DISABLE
                mon.register_callback(tool, E.PY_START, self.on_code)
                mon.register_callback(tool, E.PY_RESUME, self.on_code)
                mon.set_events(tool, E.PY_START | E.PY_RESUME)
                self.restart = mon.restart_events
                self.tool = tool
                self.mode = "sys.monitoring"
                return
        self.DISABLE = None
        sys.setprofile(self.on_profile)
        threading.setprofile(self.on_profile)
        self.tool = None
        self.mode = "setprofile"

    def reset(self):
        """Forget everything recorded so far (a cold-pass child starts with an empty recording)."""
        self.contexts = {}
        self.opens = {}
        self.lists = {}
        self.loads = []
        self.imports = set()
        self.spawns = {}
        self.ext_loads = []
        self.stack = []
        self.switch("s:")

    def stop(self):
        self.active = False
        if self.tool is not None:
            mon = sys.monitoring
            mon.set_events(self.tool, 0)
            mon.register_callback(self.tool, mon.events.PY_START, None)
            mon.register_callback(self.tool, mon.events.PY_RESUME, None)
            mon.free_tool_id(self.tool)
        else:
            sys.setprofile(None)
            threading.setprofile(None)

    # ---------------------------------------------------------------- contexts
    def switch(self, name):
        self.ctx_name = name
        s = self.contexts.get(name)
        if s is None:
            s = self.contexts[name] = set()
        self.cur = s
        if self.restart is not None:
            self.restart()

    def push(self, name):
        self.stack.append((self.ctx_name, name))
        self.switch(name)

    def pop(self, name):
        # pop up to and including `name` (robust against unbalanced inner pushes)
        while self.stack:
            prev, pushed = self.stack.pop()
            if pushed == name:
                self.switch(prev)
                return
        self.switch("s:")

    # ---------------------------------------------------------------- audit
    def audit(self, event, args):
        if not self.active:
            return
        if event == "open" or event == "sqlite3.connect":
            try:
                rp = self.rel_access(args[0])
            except Exception:
                return
            if rp is not None and not _warning_report_read():
                d = self.opens.get(self.ctx_name)
                if d is None:
                    d = self.opens[self.ctx_name] = set()
                d.add(rp)
        elif event in SPAWN_EVENTS:
            if _xdist_worker_start():
                return
            d = self.spawns.get(self.ctx_name)
            if d is None:
                d = self.spawns[self.ctx_name] = set()
            d.add(event + ":" + _program_name(event, args))
        elif event == "os.listdir" or event == "os.scandir":
            # directory listings made by the import system (path caches) or by pytest's own collection are not
            # evidence of dynamic discovery
            try:
                f = sys._getframe(1)
                for _ in range(4):
                    if f is None:
                        break
                    fn = f.f_code.co_filename
                    if "importlib" in fn and "_bootstrap" in fn or fn.startswith("<frozen") or \
                            (os.sep + "_pytest" + os.sep) in fn or (os.sep + "pluggy" + os.sep) in fn:
                        return
                    f = f.f_back
            except Exception:
                pass
            try:
                p = args[0] if args else "."
                rp = self.rel_access("." if p is None else p)
            except Exception:
                return
            if rp is not None:
                d = self.lists.get(self.ctx_name)
                if d is None:
                    d = self.lists[self.ctx_name] = set()
                d.add(rp)


def _program_name(event, args):
    """Base name of the program a spawn audit event starts ("" when unknown)."""
    try:
        prog = None
        if event == "subprocess.Popen":
            prog = args[0]
            if prog is None:
                a = args[1]
                prog = a.split()[0] if isinstance(a, (str, bytes)) else list(a)[0]
        elif event == "os.system":
            prog = args[0].split()[0]
        else:
            prog = args[0]
        prog = os.fsdecode(prog)
        return os.path.basename(prog)
    except Exception:
        return ""


def _xdist_worker_start():
    """Is this spawn pytest-xdist (execnet) starting a worker? Workers run this plugin themselves and record their
    own file reads, so the worker process is not an unrecorded program. Only the controller starts workers: inside a
    worker (PYTEST_XDIST_WORKER set) every spawn is a test's own and is recorded (review R8)."""
    if os.environ.get("PYTEST_XDIST_WORKER"):
        return False
    try:
        f = sys._getframe(2)
        for _ in range(25):
            if f is None:
                return False
            n = f.f_globals.get("__name__") or ""
            if n.startswith(("execnet.", "xdist.")) or n in ("execnet", "xdist"):
                return True
            f = f.f_back
    except Exception:
        pass
    return False


def _warning_report_read():
    """Is the current file read made by pytest formatting a captured warning for its report? (warnings.formatwarning
    -> linecache, called from _pytest.warnings.warning_record_to_str after the test phase has finished, or by the
    terminal reporter.) The text only goes into the report, never back to a test, so such reads are not evidence
    that a test read the file (see DEV_NOTES "Phase 3")."""
    try:
        f = sys._getframe(2)
        for _ in range(12):
            if f is None:
                return False
            co = f.f_code
            if co.co_name == "warning_record_to_str" and "_pytest" in co.co_filename:
                return True
            f = f.f_back
    except Exception:
        pass
    return False


def _ext_suffixes():
    try:
        import importlib.machinery
        return tuple(importlib.machinery.EXTENSION_SUFFIXES)
    except Exception:
        return (".so", ".pyd")


EXT_SUFFIXES = _ext_suffixes()


def _install_import_hooks(rec):
    import importlib
    import importlib._bootstrap as bs
    import importlib._bootstrap_external as bse

    def enter(name, origin):
        rp = rec.rel(origin) if origin else None
        if rp is None or not rp.endswith(".py"):
            return None
        ctx = "l:" + rp
        if rec.stack and rec.stack[-1][1] == ctx:
            return None
        rec.loads.append([name, rp, rec.ctx_name])
        rec.push(ctx)
        return ctx

    orig_load = bs._load_unlocked

    def _load_unlocked(spec):
        ctx = None
        if rec.active:
            try:
                origin = spec.origin if spec.has_location else None
                if origin and origin.endswith(EXT_SUFFIXES):
                    # compiled extension module: no Python code to record, but who loaded it (filtered to the
                    # repository's packages when the recording is written)
                    rec.ext_loads.append([spec.name, rec.ctx_name])
                else:
                    ctx = enter(spec.name, origin)
            except Exception:
                ctx = None
        try:
            return orig_load(spec)
        finally:
            if ctx is not None:
                rec.pop(ctx)

    bs._load_unlocked = _load_unlocked

    def wrap_exec(cls):
        orig = cls.__dict__.get("exec_module")
        if orig is None:
            return

        def exec_module(self, module):
            ctx = None
            if rec.active:
                try:
                    ctx = enter(module.__name__, getattr(module, "__file__", None))
                except Exception:
                    ctx = None
            try:
                return orig(self, module)
            finally:
                if ctx is not None:
                    rec.pop(ctx)

        cls.exec_module = exec_module

    wrap_exec(bse._LoaderBasics)
    try:
        from _pytest.assertion.rewrite import AssertionRewritingHook
        wrap_exec(AssertionRewritingHook)
    except Exception:
        pass

    orig_im = importlib.import_module
    _MACHINERY = {"_pytest.pathlib", "_pytest.python", "_pytest.main", "_pytest.config", "_pytest.doctest",
                  "_pytest.nodes", "_pytest.runner", "_pytest.fixtures"}

    def import_module(name, package=None):
        if rec.active:
            try:
                # calls made by pytest's own machinery (importing test modules and packages, e.g. package set-up
                # at the first test of a package) are collection, not test behaviour - same rule as for listings
                # (`pytest.importorskip`, called by tests, lives in _pytest.outcomes and stays recorded)
                caller = sys._getframe(1).f_globals.get("__name__", "") or ""
                if caller in _MACHINERY or caller.split(".", 1)[0] in ("pluggy", "importlib"):
                    return orig_im(name, package)
            except Exception:
                pass
            try:
                full = importlib.util.resolve_name(name, package) if name.startswith(".") else name
                rec.imports.add((rec.ctx_name, full))
            except Exception:
                pass
        return orig_im(name, package)

    import importlib.util  # noqa: F401
    importlib.import_module = import_module


def _start():
    global _REC
    if _REC is not None or not OUT:
        return
    root = _norm_root(os.environ.get("TIA_PY_ROOT") or os.getcwd())
    rec = Recorder(root)
    rec.t0 = time.time()
    _install_import_hooks(rec)
    sys.addaudithook(rec.audit)
    rec.start()
    _REC = rec


_start()

# ------------------------------------------------------------------------------------------- pytest hooks
_TESTS = {}       # nodeid -> [relpath, duration, outcome]
_FIXTURES = {}    # nodeid -> [fixture keys of wider-than-function fixtures]
_FIXNAMES = {}    # nodeid -> [all fixture names in its closure]
_DOCTESTS = set()  # nodeids of doctest items (only they see the doctest_namespace fixture)
_FIXSCOPE = {}    # fixture key -> [scope, baseid]
_ORDER = []


def _relpath(p):
    rec = _REC
    try:
        return rec.rel_access(str(p))
    except Exception:
        return None


if _REC is not None:

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_make_collect_report(collector):
        ctx = None
        if isinstance(collector, pytest.File):
            rp = _relpath(collector.path)
            if rp is not None:
                ctx = "m:" + rp
                _REC.push(ctx)
        try:
            yield
        finally:
            if ctx is not None:
                _REC.pop(ctx)

    _XDIST_IDS = []

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(node, ids):
        # pytest-xdist controller: the collection order of the suite (the cold-pass invocation uses it instead of
        # collecting the whole suite again)
        if not _XDIST_IDS:
            _XDIST_IDS.extend(ids)

    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(session):
        for item in session.items:
            rp = _relpath(getattr(item, "path", None) or item.fspath)
            _TESTS.setdefault(item.nodeid, [rp, 0.0, None])
            _ORDER.append(item.nodeid)

    def _fixture_key(fd, index):
        return "%s::%s[%s]" % (fd.baseid, fd.argname, index)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_protocol(item, nextitem):
        try:
            names = list(getattr(item, "fixturenames", ()) or ())
            info = getattr(item, "_fixtureinfo", None)
            n2d = getattr(info, "name2fixturedefs", {}) or {}
            cs = getattr(item, "callspec", None)
            idx = getattr(cs, "indices", {}) if cs is not None else {}
            keys = []
            for n in names:
                defs = n2d.get(n)
                if not defs:
                    continue
                fd = defs[-1]
                if fd.scope != "function":
                    keys.append(_fixture_key(fd, idx.get(n, 0)))
            _FIXTURES[item.nodeid] = keys
            _FIXNAMES[item.nodeid] = names
            if type(item).__module__ == "_pytest.doctest":
                _DOCTESTS.add(item.nodeid)
        except Exception:
            pass
        if item.nodeid not in _TESTS:
            _TESTS[item.nodeid] = [_relpath(getattr(item, "path", None) or item.fspath), 0.0, None]
        ctx = "t:" + item.nodeid
        _REC.push(ctx)
        try:
            yield
        finally:
            _REC.pop(ctx)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_fixture_setup(fixturedef, request):
        ctx = None
        if fixturedef.scope != "function":
            key = _fixture_key(fixturedef, getattr(request, "param_index", 0))
            _FIXSCOPE[key] = [fixturedef.scope, fixturedef.baseid]
            ctx = "f:" + key
            _REC.push(ctx)
        try:
            yield
        finally:
            if ctx is not None:
                _REC.pop(ctx)

    def pytest_runtest_logreport(report):
        t = _TESTS.get(report.nodeid)
        if t is None:
            t = _TESTS[report.nodeid] = [None, 0.0, None]
        t[1] += getattr(report, "duration", 0.0) or 0.0
        if report.failed and os.environ.get("TIA_PY_COLD_LOG"):
            try:
                os.write(1, ("\n%s %s\n%s\n" % (report.nodeid, report.when, report.longreprtext[-3000:])).encode())
            except Exception:
                pass
        if report.when == "call" or (report.when == "setup" and report.outcome != "passed"):
            t[2] = report.outcome
        elif report.when == "teardown" and report.outcome == "failed":
            t[2] = "failed"

    def _write_raw(config, kind):
        rec = _REC
        plugins = []
        try:
            for name, plugin in config.pluginmanager.list_name_plugin():
                f = getattr(plugin, "__file__", None)
                if f:
                    rp = rec.rel(f)
                    if rp:
                        plugins.append(rp)
        except Exception:
            pass
        modules = {}
        ext_modules = {}
        mods = list(sys.modules.items())
        for name, m in mods:
            f = getattr(m, "__file__", None)
            if isinstance(f, str):
                rp = rec.rel(f)
                if rp and rp.endswith(".py"):
                    modules[name] = rp
        repo_top = {n.split(".")[0] for n in modules}
        for name, m in mods:
            f = getattr(m, "__file__", None)
            # compiled extension modules of the repository's packages (wherever the build put the binary: in the
            # tree, in a build directory of an editable install, or in site-packages)
            if isinstance(f, str) and f.endswith(EXT_SUFFIXES) and name.split(".")[0] in repo_top:
                ext_modules[name] = rec.rel(f) or ""
        ext_loads = sorted({(n, c) for n, c in rec.ext_loads if n in ext_modules})
        try:
            ini = {"python_files": list(config.getini("python_files")),
                   "python_classes": list(config.getini("python_classes")),
                   "python_functions": list(config.getini("python_functions")),
                   "testpaths": list(config.getini("testpaths")),
                   "norecursedirs": list(config.getini("norecursedirs"))}
        except Exception:
            ini = {}
        try:
            rootdir = rec.rel_access(str(config.rootpath)) or "."
        except Exception:
            rootdir = "."
        try:
            import _pytest
            pytest_version = getattr(pytest, "__version__", "") or getattr(_pytest, "__version__", "")
        except Exception:
            pytest_version = ""
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        data = {
            "pass": kind,
            "worker": worker, "pid": os.getpid(), "mode": rec.mode, "python": sys.version.split()[0],
            "pytest": pytest_version,
            "root": rec.root, "rootdir": rootdir, "args": [str(a) for a in config.args],
            "inifile": rec.rel_access(str(config.inipath)) if getattr(config, "inipath", None) else None,
            "ini": ini, "seconds": round(time.time() - rec.t0, 3),
            "codes": rec.codes,
            "contexts": {k: sorted(v) for k, v in rec.contexts.items() if v},
            "opens": {k: sorted(v) for k, v in rec.opens.items()},
            "lists": {k: sorted(v) for k, v in rec.lists.items()},
            "loads": rec.loads,
            "imports": sorted([list(x) for x in rec.imports]),
            "spawns": {k: sorted(v) for k, v in rec.spawns.items()},
            "tests": _TESTS, "order": _ORDER, "fixtures": _FIXTURES, "fixnames": _FIXNAMES, "doctests": sorted(_DOCTESTS),
            "fixscope": _FIXSCOPE, "plugins": sorted(set(plugins)), "modules": modules,
            "ext_modules": ext_modules, "ext_loads": [list(x) for x in ext_loads],
            "collected_order": list(_XDIST_IDS),
            "sys_path": sorted({rec.rel_access(p) for p in sys.path if isinstance(p, str) and p}
                               - {None}),
            "cold": _COLD_STATE,
        }
        os.makedirs(OUT, exist_ok=True)
        path = os.path.join(OUT, "raw-%s-%s-%d.json" % (kind, worker, os.getpid()))
        with open(path + ".tmp", "w") as fh:
            json.dump(data, fh)
        os.replace(path + ".tmp", path)

    @pytest.hookimpl(trylast=True)
    def pytest_unconfigure(config):
        rec = _REC
        if rec is None or not rec.active:
            return
        _cold_finish()
        rec.stop()
        _write_raw(config, "cold-main" if COLD_ONLY else "main")

    # ------------------------------------------------------------------------------- the cold pass
    # Cross-test state (caches, memoised results, mutated module state) hides evidence: the test that first needs a
    # value computes it, later tests reuse it and the recording links the computing code to the first test only.
    # The cold pass re-runs every test file twice, each time in a fresh copy of the process forked right before
    # collection (after pytest start-up and the initial conftests), collecting only that file and running its tests
    # in reverse order ("rev") and in file order ("fwd"); slow files are split into contiguous chunks, each in its
    # own process.  So (1) no state can cross from one test file to another, and (2) inside a file the last (rev)
    # and the first (fwd) test that needs a value compute it.  `select` takes the union of all recordings and, for
    # a changed block whose set of executing tests inside a test file differs between the runs, widens to the tests
    # between those two (state crossed tests there).  See DEV_NOTES.md "Cross-test state".

    _COLD_STATE = {"enabled": False}
    _KEEP = []
    _COORD = {}

    def _cold_wanted():
        if COLD in ("", "0") or not hasattr(os, "fork"):
            return False
        if os.environ.get("PYTEST_XDIST_WORKER"):
            return False
        return True

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_collection(session):
        if _cold_wanted() and not _COORD:
            try:
                if session.config.pluginmanager.hasplugin("dsession"):
                    raise RuntimeError("pytest-xdist controller: cold pass runs in a separate serial invocation")
                _cold_fork_coordinator(session)
            except Exception as ex:
                _COLD_STATE.update({"enabled": False, "error": "%s: %s" % (type(ex).__name__, ex)})
        yield

    def _cold_fork_coordinator(session):
        try:
            # one basetemp for every process (pytest would otherwise create - and prune - one per process)
            tpf = getattr(session.config, "_tmp_path_factory", None)
            if tpf is not None:
                tpf.getbasetemp()
        except Exception:
            pass
        r, w = os.pipe()
        sys.stdout.flush()
        sys.stderr.flush()
        pid = os.fork()
        if pid == 0:
            os.close(w)
            code = 0
            try:
                _cold_coordinator(session, r)
            except BaseException:
                code = 3
            os._exit(code)
        os.close(r)
        _COORD.update({"pid": pid, "w": w, "session": session})
        _COLD_STATE.update({"enabled": True, "workers": max(1, int(COLD or 1))})

    class _SkipCollection:
        """Cold-only invocation with the main pass's collection order at hand: the parent does not collect the suite
        (each cold run collects its own file in a fresh process anyway)."""

        @pytest.hookimpl(tryfirst=True)
        def pytest_collection(self, session):
            return True

    if COLD_ONLY:
        @pytest.hookimpl(trylast=True)
        def pytest_configure(config):
            if _cold_wanted() and _main_pass_files() is not None:
                config.pluginmanager.register(_SkipCollection(), "tia-py-skip-collection")

        @pytest.hookimpl(tryfirst=True)
        def pytest_runtestloop(session):
            # cold-only invocation (baselines run under pytest-xdist): collect, run the cold pass, run nothing else
            _cold_run(session)
            return True
    else:
        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_runtestloop(session):
            try:
                if session.config.pluginmanager.hasplugin("dsession"):
                    # pytest-xdist controller: from here on it only schedules tests and formats reports (for
                    # example warnings forwarded by the workers, which reads the source lines they point at); no
                    # test runs in this process, so nothing it does from now on counts as session start-up
                    _REC.switch("e:")
            except Exception:
                pass
            yield
            # anything after the last test (session finish hooks, reports) cannot change a test's outcome
            _REC.switch("e:")
            _cold_run(session)

    def _cold_run(session):
        if not _COORD or "done" in _COORD:
            return
        _COORD["done"] = True
        files = []
        seen = {}
        if COLD_ONLY and not session.items and _main_pass_files() is not None:
            # separate cold-pass invocation (baseline under pytest-xdist) that skipped collection: files, test
            # order and durations come from the main pass's recordings
            files = _main_pass_files()
        else:
            known = _TESTS
            if COLD_ONLY:
                # this process ran no test: durations from the main pass (chunking, scheduling, deadlines)
                known = _main_pass_durations()
            for item in session.items:
                p = str(getattr(item, "path", None) or item.fspath)
                if p not in seen:
                    seen[p] = len(files)
                    files.append([p, 0.0, []])
                t = known.get(item.nodeid)
                d = (t[1] or 0.0) if t else 0.0
                files[seen[p]][1] += d
                files[seen[p]][2].append(round(d, 4))
        t0 = time.time()
        msg = json.dumps({"files": files}).encode()
        # length-prefixed: the coordinator must not wait for end-of-file, because processes the tests forked (pool
        # workers left alive, daemons) inherited the write end of the pipe and keep it open
        try:
            with os.fdopen(_COORD["w"], "wb") as fh:
                fh.write(b"%012d" % len(msg) + msg)
        except OSError:
            pass
        try:
            _, status = os.waitpid(_COORD["pid"], 0)
        except ChildProcessError:
            status = -1
        _COLD_STATE.update({"files": len(files), "seconds": round(time.time() - t0, 2), "status": status})

    _MAIN_FILES = []

    def _main_pass_files():
        """[[absolute path, seconds, [durations in collection order]]] from the main pass under pytest-xdist (the
        controller's collection order plus the workers' durations), or None when that order was not recorded."""
        if _MAIN_FILES:
            return _MAIN_FILES[0]
        import glob as _glob
        ids = None
        for f in sorted(_glob.glob(os.path.join(OUT, "raw-main-main-*.json"))):
            try:
                with open(f) as fh:
                    ids = json.load(fh).get("collected_order") or None
            except (OSError, ValueError):
                ids = None
        res = None
        if ids:
            dur = _main_pass_durations()
            files, seen = [], {}
            for nid in ids:
                t = dur.get(nid)
                rp = t[0] if t and t[0] else None
                if rp is None:
                    res = None
                    files = None
                    break
                p = os.path.join(_REC.root, rp)
                if p not in seen:
                    seen[p] = len(files)
                    files.append([p, 0.0, []])
                d = t[1] or 0.0
                files[seen[p]][1] += d
                files[seen[p]][2].append(round(d, 4))
            res = files
        _MAIN_FILES.append(res)
        return res

    def _main_pass_durations():
        import glob as _glob
        out = {}
        for f in sorted(_glob.glob(os.path.join(OUT, "raw-main-*.json"))):
            try:
                with open(f) as fh:
                    tests = json.load(fh).get("tests", {})
            except (OSError, ValueError):
                continue
            for nid, v in tests.items():
                if v:
                    prev = out.get(nid)
                    out[nid] = [v[0] or (prev[0] if prev else None), (prev[1] if prev else 0.0) + (v[1] or 0.0), v[2]]
        return out

    def _cold_finish():
        if _COORD and "done" not in _COORD:
            # the main loop never reached its end (interrupted): release the coordinator
            _COORD["done"] = True
            try:
                os.close(_COORD["w"])
                os.waitpid(_COORD["pid"], 0)
            except OSError:
                pass
            _COLD_STATE.update({"enabled": False, "error": "main run did not complete"})

    def _cold_coordinator(session, r):
        import select
        parent = os.getppid()
        buf = b""
        need = None
        while need is None or len(buf) < need:
            ready, _, _ = select.select([r], [], [], 1.0)
            if not ready:
                if os.getppid() != parent:   # the main run died: nothing to do
                    return
                continue
            b = os.read(r, 1 << 20)
            if not b:
                return                       # main run ended without sending the file list
            buf += b
            if need is None and len(buf) >= 12:
                need = 12 + int(buf[:12])
        os.close(r)
        files = json.loads(buf[12:need].decode())["files"]
        workers = max(1, int(COLD or 1))
        # every file twice: in reverse order (the last test needing a value computes it) and in forward order (the
        # first one does). A slow file is split into contiguous chunks of its tests (balanced by main-run time), each
        # run in its own fresh process, so that one dominant file does not serialise the pass. Chunking keeps the
        # interval bounds: over all chunks, the first forward executor is still the earliest test needing the
        # block and the last reverse executor the latest. Slowest units first so that the workers finish together.
        total = sum(f[1] for f in files)
        target = max(2.0, total / ((2.0 if os.environ.get("TIA_PY_COLD_ORDERS") == "2" else 1.0) * 2.0 * workers))
        if os.environ.get("TIA_PY_COLD_TARGET"):     # self-test: force chunking
            target = float(os.environ["TIA_PY_COLD_TARGET"])
        units = []
        for path, secs, durs in files:
            k = 1
            if secs > target and len(durs) > 1 and target > 0:
                k = min(8, len(durs), int(secs // target) + 1)
            bounds = [0]
            if k > 1:
                acc, cut = 0.0, 1
                for i, d in enumerate(durs):
                    acc += d
                    if cut < k and acc >= secs * cut / k and i + 1 < len(durs):
                        bounds.append(i + 1)
                        cut += 1
            bounds.append(len(durs))
            n = len(bounds) - 1
            for c in range(n):
                a, b = bounds[c], bounds[c + 1]
                units.append((sum(durs[a:b]), path, (c, n, a, b, len(durs))))
        queue = []
        two = os.environ.get("TIA_PY_COLD_ORDERS") == "2"
        for secs, path, chunk in sorted(units, key=lambda x: -x[0]):
            queue.append((path, secs, "rev", chunk))
            if two:
                queue.append((path, secs, "fwd", chunk))
        running = {}
        result = {}
        started, took = {}, {}
        import signal
        while queue or running:
            while queue and len(running) < workers:
                path, secs, direction, chunk = queue.pop(0)
                sys.stdout.flush()
                sys.stderr.flush()
                pid = os.fork()
                if pid == 0:
                    code = 0
                    try:
                        code = _cold_child(session, path, direction, chunk)
                    except BaseException:
                        code = 4
                    os._exit(code)
                tag = direction if chunk[1] == 1 else "%s#%d/%d" % (direction, chunk[0] + 1, chunk[1])
                running[pid] = ((path, tag), time.time() + 120 + 10 * secs)
                started[pid] = time.time()
            pid, status = os.waitpid(-1, os.WNOHANG)
            if pid == 0:
                now = time.time()
                for p, ((path, direction), deadline) in list(running.items()):
                    if now > deadline:
                        try:
                            os.kill(p, signal.SIGKILL)
                        except OSError:
                            pass
                        result["%s %s" % (direction, _REC.rel_access(path) or path)] = "timeout"
                time.sleep(0.02)
                continue
            if pid in running:
                (path, direction), _ = running.pop(pid)
                key = "%s %s" % (direction, _REC.rel_access(path) or path)
                took[key] = round(time.time() - started.pop(pid, time.time()), 3)
                if key not in result:
                    result[key] = "ok" if status == 0 else "exit status %s" % status
        os.makedirs(OUT, exist_ok=True)
        with open(os.path.join(OUT, "cold-summary.json"), "w") as fh:
            json.dump({"files": result, "seconds": took}, fh)

    def _cold_child(session, path, direction, chunk=None):
        config = session.config
        logp = os.environ.get("TIA_PY_COLD_LOG")
        devnull = os.open(os.path.join(logp, "cold-%d.log" % os.getpid()) if logp else os.devnull,
                          os.O_RDWR | os.O_CREAT, 0o644)
        capman = config.pluginmanager.getplugin("capturemanager")
        # private capture files (the parent's are shared through the fork) and no terminal output
        if capman is not None and getattr(capman, "_global_capturing", None) is not None:
            try:
                # keep the inherited capture objects alive: collecting them would emit ResourceWarnings, which
                # suites running with `-W error` turn into failures of the first test
                _KEEP.append(capman._global_capturing)
                capman._global_capturing = None
            except Exception:
                capman = None
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        if capman is not None:
            try:
                capman.start_global_capturing()
                capman.suspend_global_capture()
            except Exception:
                pass
        if os.environ.get("TIA_PY_FRESH_CACHE") == "1":
            os.environ["XDG_CACHE_HOME"] = os.path.join(OUT, "xdg-cache-cold-%d" % os.getpid())
        _REC.reset()
        for d in (_TESTS, _FIXTURES, _FIXNAMES, _FIXSCOPE):
            d.clear()
        del _ORDER[:]
        _DOCTESTS.clear()
        _COLD_STATE.clear()
        _COLD_STATE.update({"file": _REC.rel_access(path), "direction": direction})
        items = list(session.perform_collect([path]))
        if chunk and chunk[1] > 1:
            c, n, a, b, count = chunk
            if len(items) != count:
                return 5                     # collection differs from the main run: the file counts as missing
            items = items[a:b]
            _COLD_STATE["chunk"] = [c, n]
        if direction == "rev":
            items.reverse()
        for i, item in enumerate(items):
            nxt = items[i + 1] if i + 1 < len(items) else None
            item.config.hook.pytest_runtest_protocol(item=item, nextitem=nxt)
        _REC.switch("e:")
        _REC.stop()
        _write_raw(config, "cold")
        return 0
