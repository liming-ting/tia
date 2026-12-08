#!/usr/bin/env python3
"""Self-test of tia-py on a toy project: one case per selection rule.

    python3 run_selftest.py [--python PY]

PY is an interpreter with pytest installed (default: this interpreter). The toy project is copied to a temporary
git repository, a baseline is built (runs the toy's 11 tests once), then every case edits the tree, runs
`tia-py select` and checks which tests are (and are not) selected. Exit code 0 = all cases passed.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
TIA = os.path.join(os.path.dirname(HERE), "tia-py")

C = "tests/test_core.py::"
M = "tests/test_misc.py::"
S = "tests/test_shapes.py::"
ALL = [C + t for t in ("test_add", "test_sub", "test_scale", "test_lookup", "test_table")] + \
      [M + t for t in ("test_plus", "test_version", "test_num", "test_other")] + \
      [S + t for t in ("test_shape_sides", "test_circle")]


def run(cmd, cwd, check=True, timeout=600):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise SystemExit("failed: %s\n%s\n%s" % (cmd, p.stdout[-3000:], p.stderr[-3000:]))
    return p


def edit(root, path, old, new):
    p = os.path.join(root, path)
    with open(p) as fh:
        s = fh.read()
    if old is None:
        s = new
    else:
        assert old in s, (path, old)
        s = s.replace(old, new, 1)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write(s)


def write(root, path, text):
    p = os.path.join(root, path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write(text)


# case: (name, edits, must_select, must_not_select, expectations)
# edits: list of (path, old, new) replacements, or (path, None, full_text) for new files
CASES = [
    ("function body", [("pkg/core.py", "return a + b", "return b + a")],
     [C + "test_add", M + "test_plus"], [C + "test_sub", M + "test_num", S + "test_circle"], {"run_all": False, "safety": 0}),
    ("load-level statement (constant used in a function)", [("pkg/consts.py", "FACTOR = 2", "FACTOR = 3")],
     [C + "test_scale"], [S + "test_circle", S + "test_shape_sides", M + "test_num"],
     {"run_all": False, "rule": "load-level"}),
    ("re-export in __init__", [("pkg/__init__.py", "from .core import add as plus", "from .core import sub as plus")],
     [M + "test_plus"], [S + "test_circle", C + "test_scale", C + "test_lookup"], {"run_all": False, "rule": "load-level"}),
    ("class attribute", [("pkg/shapes.py", "    sides = 4\n", "    sides = 5\n")],
     [S + "test_shape_sides", S + "test_circle"], [C + "test_add", M + "test_num"], {"run_all": False}),
    ("block no test executed", [("pkg/core.py", "return 42", "return 43")],
     [], [S + "test_circle", M + "test_num"], {"run_all": False, "rule": "uncovered"}),
    ("data file read at run time", [("pkg/data/table.txt", "b 2", "b 3")],
     [C + "test_table"], [C + "test_add", S + "test_circle"], {"run_all": False, "safety": 0}),
    ("pytest configuration", [("pyproject.toml", 'testpaths = ["tests"]', 'testpaths = ["tests"]\naddopts = "-q"')],
     ALL, [], {"run_all": True, "rule": "global-config"}),
    ("project URLs only", [("pyproject.toml", "example.invalid/toy", "example.invalid/toy2")],
     [], ALL, {"run_all": False}),
    ("new module nobody imports", [("pkg/extra.py", None, "X = 1\n")], [], ALL, {"run_all": False, "rule": "new-file"}),
    ("new test file", [("tests/test_new.py", None, "def test_new():\n    assert True\n")],
     ["tests/test_new.py"], [C + "test_add"], {"run_all": False}),
    ("test function body", [("tests/test_core.py", "assert core.sub(3, 1) == 2", "assert core.sub(4, 2) == 2")],
     [C + "test_sub"], [C + "test_add", M + "test_num"], {"run_all": False, "safety": 0}),
    ("test module load level", [("tests/test_core.py", "from pkg import core\n", "from pkg import core\n\nLIMIT = 3\n")],
     [C + "test_add", C + "test_table", "tests/test_core.py"], [M + "test_num"], {"run_all": False}),
    ("conftest fixture body", [("tests/conftest.py", "return 3", "return 4")],
     [M + "test_num"], [M + "test_other", C + "test_add"], {"run_all": False, "safety": 0}),
    ("conftest load level", [("tests/conftest.py", "import pytest\n", "import pytest\n\nSEED = 1\n")],
     ALL, [], {"rule": "load-level"}),
    ("docstring only", [("pkg/core.py", "Multiply by FACTOR.", "Multiply x by FACTOR.")],
     [C + "test_scale"], [C + "test_add", M + "test_num", S + "test_circle"], {"run_all": False}),
    ("documentation", [("README.md", "Toy package", "A toy package")], [], ALL, {"run_all": False}),
    ("comment only", [("pkg/core.py", "def sub(a, b):", "def sub(a, b):  # subtract")], [], ALL,
     {"run_all": False, "class": "noop"}),
]


P = "tests/sub/test_params.py::"
K = "tests/test_cache.py::"
U = "tests/test_unit.py::TestGreet::"
ODD = [P + "test_odd[%s]" % v for v in ("a b", "\\xfc", "x[1]", "a::b", "a/b")]
DOCT = "src/shp/docs.py::shp.docs.double"
LING = "tests/test_lingering.py::test_leaves_a_process_behind"
SH_ALL = ODD + [P + "test_extra", P + "test_cache_again", K + "test_first", K + "test_second", K + "test_third",
                U + "test_greet", U + "test_triple", DOCT, LING]

# second project: src layout + pythonpath, namespace package, a cache shared between tests (inside one test file
# and across files), doctests, unittest classes, parametrised ids with odd characters, conftest at two levels
SHAPES_CASES = [
    ("cache filled by an earlier test (cross-test state)", [("src/shp/cache.py", "return key.upper()", "return key.lower()")],
     [K + "test_first", K + "test_second", K + "test_third", P + "test_cache_again"], [U + "test_greet", DOCT] + ODD,
     {"run_all": False, "rule": "cross-test-state"}),
    ("src layout + namespace package body", [("src/nsp/sub/mod.py", '"hello " + name', '"hello " + name.strip()')],
     [U + "test_greet"], [U + "test_triple", K + "test_first", DOCT], {"run_all": False, "safety": 0}),
    ("doctest example", [("src/shp/docs.py", ">>> double(2)\n    4", ">>> double(3)\n    6")],
     [DOCT], [U + "test_greet", K + "test_first"], {"run_all": False}),
    ("unittest method body", [("tests/test_unit.py", "docs.triple(2), 6", "docs.triple(3), 9")],
     [U + "test_triple"], [U + "test_greet", DOCT, K + "test_first"], {"run_all": False, "safety": 0}),
    ("unittest setUp", [("tests/test_unit.py", 'self.name = "bob"', 'self.name = "bob" if True else ""')],
     [U + "test_greet", U + "test_triple"], [DOCT, K + "test_first"], {"run_all": False}),
    ("parametrised test with odd ids", [("tests/sub/test_params.py", "base == 20 and", "base == 20 and v and")],
     ODD, [P + "test_extra", K + "test_first", DOCT], {"run_all": False, "safety": 0}),
    ("nested conftest fixture body", [("tests/sub/conftest.py", "return 1", "return 1 + 0")],
     [P + "test_extra"], ODD + [K + "test_first", U + "test_greet"], {"run_all": False, "safety": 0}),
    ("modified non-code file nothing read", [("release.cfg", "version = 0.1", "version = 0.2")],
     [], SH_ALL, {"run_all": False, "rule": "unread-file"}),
    ("deleted non-code file nothing read", [("release.cfg", "*delete*", None)], SH_ALL, [], {"run_all": True}),
    ("CI file that looks like a lockfile", [(".github/workflows/actions.lock", "sha1", "sha2")],
     [], SH_ALL, {"run_all": False}),
    ("pytest configuration file", [("pyproject.toml", 'addopts = "--doctest-modules"', 'addopts = "--doctest-modules -q"')],
     SH_ALL, [], {"run_all": True}),
]


# third project: a compiled extension module (cpkg._speed, "built" by the self-test from a C file outside the
# repository; the repository holds its Cython source), docstring readers, dynamic imports, captured warnings
EA = "tests/test_api.py::"
ED = "tests/test_docs.py::"
EXT_ALL = [EA + t for t in ("test_double", "test_triple", "test_plain")] + ["tests/test_direct.py::test_direct_twice",
          "tests/test_pure.py::test_pure", "tests/test_dyn.py::test_discover", "tests/test_warn.py::test_warn"] + \
    [ED + t for t in ("test_thing_helper", "test_thing_other", "test_color_name", "test_color_other", "test_summary",
                      "test_documented_call", "test_unrelated")] + ["tests/fx/test_fix.py::test_tripled",
                                                                                "tests/fx/test_fix.py::test_fx_other",
                                                                                "tests/test_dyn.py::test_discover_other",
                                                                                "tests/test_pool.py::test_pool_double"]
EXT_IMPORTERS = [EA + "test_double", EA + "test_triple", EA + "test_plain", "tests/test_direct.py::test_direct_twice"]
EXT_OTHERS = ["tests/test_pure.py::test_pure", "tests/test_dyn.py::test_discover", "tests/test_warn.py::test_warn",
              ED + "test_thing_helper", ED + "test_summary"]
EXT_CASES = [
    ("compiled: Cython function body (users of the module's names, and tests that used a process pool)",
     [("cpkg/_speed.pyx", "return 2 * x", "return x + x")],
     [EA + "test_double", EA + "test_triple", "tests/test_direct.py::test_direct_twice",
      "tests/test_pool.py::test_pool_double"], [EA + "test_plain"] + EXT_OTHERS,
     {"run_all": False, "rule": "compiled-names"}),
    # every importer: a conftest loaded at session start imports the module's importer, so (review R1) everything
    ("compiled: Cython module-level line (every importer)", [("cpkg/_speed.pyx", "CONST = 1", "CONST = 2")],
     EXT_ALL, [], {"run_all": True, "rule": "compiled-module"}),
    ("compiled: cimported .pxd (every importer of the cimporting module)",
     [("cpkg/helpers.pxd", "x < 1000", "x < 2000")], EXT_ALL, [],
     {"run_all": True, "rule": "compiled-module"}),
    ("compiled: C header named by `cdef extern from`", [("csrc/lib.h", "return x;", "return x + 0;")],
     EXT_ALL, [], {"run_all": True, "rule": "compiled-module"}),
    ("compiled: comment only", [("cpkg/_speed.pyx", "def thrice(x):", "def thrice(x):  # three")], [], EXT_ALL,
     {"run_all": False, "class": "noop"}),
    ("compiled: source of a module no test loaded, no test starts programs (R9: everything)",
     [("cpkg/_unused.pyx", "return 0", "return 1")], EXT_ALL, [], {"run_all": True, "rule": "compiled-unloaded"}),
    ("compiled: C file no build file or source refers to", [("tools/gen.c", "return 0;", "return 1;")], [], EXT_ALL,
     {"run_all": False, "rule": "unread-file"}),
    ("data file no build file names; a build tool ran at session start (left out)",
     [("cpkg/notes.dat", "some notes", "other notes")], [], EXT_ALL, {"run_all": False, "rule": "unread-file"}),
    ("data file a build file names; a build tool ran at session start (its tests: all)",
     [("cpkg/table.dat", "beta 2", "beta 3")], EXT_ALL, [], {"rule": "unread-file"}),
    ("docstring of a @staticmethod (users of the class name, R3)", [("cpkg/other.py", "Helper doc.", "Helper docs.")],
     [ED + "test_thing_helper", ED + "test_thing_other"], [EA + "test_double"], {"run_all": False}),
    ("conftest imports a name and uses it in a fixture (its whole scope, R1)",
     [("cpkg/api.py", "def triple(x):", "def triple(x, k=1):")],
     [EA + "test_triple", "tests/fx/test_fix.py::test_tripled", "tests/fx/test_fix.py::test_fx_other"],
     ["tests/test_pure.py::test_pure", ED + "test_summary"], {"run_all": False}),
    ("conftest imports a name and uses it at load level (its whole scope)",
     [("cpkg/api.py", "def double(x):", "def double(x, k=1):")],
     [EA + "test_double", "tests/fx/test_fix.py::test_tripled", "tests/fx/test_fix.py::test_fx_other"],
     ["tests/test_pure.py::test_pure"], {"run_all": False}),
    ("class docstring (users of the class name, R3; not a class-body change)",
     [("cpkg/other.py", "A thing.", "A thing, changed.")], [ED + "test_thing_other", ED + "test_thing_helper"],
     [EA + "test_double"], {"run_all": False}),
    ("docstring under an unknown class decorator (users of the class)", [("cpkg/other.py", "Label doc.", "Label docs.")],
     [ED + "test_color_name", ED + "test_color_other"], [EA + "test_double"], {"run_all": False}),
    ("docstring read at import by a module that imports the function",
     [("cpkg/docmod.py", "Hello world.", "Goodbye world.")], [ED + "test_summary"], [EA + "test_double"],
     {"run_all": False}),
    ("docstring; the import-time reader cannot reach the function (users, R3)",
     [("cpkg/docmod.py", "Other doc.", "Other docs.")], [ED + "test_unrelated"], [ED + "test_summary"],
     {"run_all": False}),
    ("test module load level: dynamic importers that never imported it",
     [("tests/test_pure.py", "from cpkg import other\n", "from cpkg import other\n\nLIMIT = 3\n")],
     ["tests/test_pure.py"], ["tests/test_dyn.py::test_discover", EA + "test_double"], {"run_all": False}),
    ("source load level: module imported dynamically at baseline",
     [("cpkg/other.py", "import warnings\n", "import warnings\n\nLIMIT = 5\n")],
     ["tests/test_dyn.py::test_discover"], [EA + "test_double", "tests/test_dyn.py::test_discover_other"],
     {"run_all": False}),
    ("captured warning formatted from a source file is not a read of it",
     [("cpkg/other.py", "    return x\n", "    return x + 0\n")],
     [EA + "test_plain", "tests/test_pure.py::test_pure"], ["tests/test_warn.py::test_warn"], {"run_all": False}),
]

PL_ALL = ["tests/test_fixture.py::test_with_fixture", "tests/test_fixture.py::test_without_fixture",
          "tests/test_mod.py::test_direct"]
PLUG_CASES = [
    ("plugin conftest imports a name, uses it in a fixture (its whole scope, R1)",
     [("pkg/mod.py", "def used_in_fixture(x):", "def used_in_fixture(x, k=1):")], PL_ALL, [], {}),
    ("plugin conftest imports a name, uses it at load level (its whole scope)",
     [("pkg/mod.py", "def used_at_load(x):", "def used_at_load(x, k=1):")], PL_ALL, [], {}),
    ("module a plugin conftest imports and uses at load level is deleted (its whole scope)",
     [("pkg/mod.py", "*delete*", None)], PL_ALL, [], {}),
]

EXT_C = r"""
#define PY_SSIZE_T_CLEAN
#include <Python.h>
static PyObject *twice(PyObject *self, PyObject *a) { return PyLong_FromLong(2 * PyLong_AsLong(a)); }
static PyObject *thrice(PyObject *self, PyObject *a) { return PyLong_FromLong(3 * PyLong_AsLong(a)); }
static PyMethodDef M[] = {{"twice", twice, METH_O, "Twice x."}, {"thrice", thrice, METH_O, ""}, {NULL, NULL, 0, NULL}};
static struct PyModuleDef D = {PyModuleDef_HEAD_INIT, "_speed", NULL, -1, M};
PyMODINIT_FUNC PyInit__speed(void) { return PyModule_Create(&D); }
"""


def build_extension(root, tmp, py, code=None, name="_speed"):
    """Compile cpkg/_speed for interpreter `py` (C compiler needed); False if that is not possible here."""
    import shutil as _sh
    cc = _sh.which("cc") or _sh.which("gcc") or _sh.which("clang")
    if not cc:
        return False
    info = subprocess.run([py, "-c", "import sysconfig, json; print(json.dumps([sysconfig.get_paths()['include'], "
                           "sysconfig.get_config_var('EXT_SUFFIX')]))"], capture_output=True, text=True)
    if info.returncode != 0:
        return False
    inc, suffix = json.loads(info.stdout)
    src = os.path.join(tmp, name + ".c")
    with open(src, "w") as fh:
        fh.write(code or EXT_C)
    p = subprocess.run([cc, "-shared", "-fPIC", "-O0", "-I", inc, "-o", os.path.join(root, "cpkg", name + suffix),
                        src], capture_output=True, text=True)
    return p.returncode == 0


# review projects (independent safety review of the Phase 3 narrowings; each case is a confirmed or possible miss)
RV1_ALL = ["tests/test_dyn.py::test_a", "tests/test_dyn.py::test_b", "tests/test_make.py::test_make_check",
           "tests/test_other.py::test_other", "tests/test_reg.py::test_fast"]
RV1_CASES = [
    ("R4 compiled: local function handed to a registry at module level",
     [("cpkg/_impl.pyx", "return x + 1", "return x + 2")], ["tests/test_reg.py::test_fast"], [], {}),
    ("R5 build file in a compiled language (build.rs): configuration",
     [("build.rs", "rustc-cfg=fast", "rustc-cfg=faster")], RV1_ALL, [], {"run_all": True}),
    ("R6 restricted dynamic-import site, no cold pass: cache users",
     [("cpkg/plug.py", "LIMIT = 3", "LIMIT = 4")], ["tests/test_dyn.py::test_a", "tests/test_dyn.py::test_b"], [], {}),
    ("R7 a test runs a build tool whose recipe reads a data file",
     [("cpkg/notes.dat", "x", "y")], ["tests/test_make.py::test_make_check"], ["tests/test_other.py::test_other"],
     {"run_all": False}),
]
RV2_ALL = ["tests/test_cli.py::test_help", "tests/test_other.py::test_other"]
RV2_CASES = [
    ("R2 decorator = method of an external object (reads the docstring)",
     [("pkg/cli.py", '"""Say hello."""', '"""Say hi."""')], ["tests/test_cli.py::test_help"],
     ["tests/test_other.py::test_other"], {"run_all": False}),
]
RV3_ALL = ["tests/test_a.py::test_uses", "tests/test_b.py::test_clean"]
RV3_CASES = [
    ("R1 conftest imports a fixture (registered by namespace scan)",
     [("pkg/fixtures.py", "@pytest.fixture\n", "@pytest.fixture(autouse=True)\n")], RV3_ALL, [], {}),
]
RV4_ALL = ["tests/test_other.py::test_other", "tests/test_shell.py::test_greet", "tests/test_shell.py::test_help"]
RV4_CASES = [
    ("R3 docstring read at test time by code outside the repository",
     [("pkg/shell.py", '"""Greet someone."""', '"""Greet a person."""')], ["tests/test_shell.py::test_help"],
     ["tests/test_other.py::test_other"], {"run_all": False}),
    ("R9 compiled source of no module, no test starts programs",
     [("fastmod.pyx", "x + 1", "x + 2")], RV4_ALL, [], {"run_all": True}),
]
RV_IMPL_C = r"""
#define PY_SSIZE_T_CLEAN
#include <Python.h>
static PyObject *fast(PyObject *s, PyObject *a) { return PyLong_FromLong(PyLong_AsLong(a) + 1); }
static PyMethodDef M[] = {{"fast", fast, METH_O, ""}, {NULL, NULL, 0, NULL}};
static struct PyModuleDef D = {PyModuleDef_HEAD_INIT, "_impl", NULL, -1, M};
PyMODINIT_FUNC PyInit__impl(void) {
  PyObject *m = PyModule_Create(&D);
  PyObject *r = PyImport_ImportModule("cpkg.registry");
  PyObject *f = PyObject_GetAttrString(m, "fast");
  PyObject_CallMethod(r, "register", "sO", "fast", f);
  return m;
}
"""

def apply_edits(root, edits):
    for path, old, new in edits:
        if old == "*delete*":
            os.remove(os.path.join(root, path))
        elif old is None:
            write(root, path, new)
        else:
            edit(root, path, old, new)


def contract_problems(res, universe):
    """Checks of tia/CONTRACT.md that hold for every result."""
    pr = []
    for k in ("schema_version", "engine", "status", "base", "granularity", "run_all", "run_all_reasons", "selected",
              "groups", "time", "changed", "seconds", "precise", "safety", "safety_reasons"):
        if k not in res:
            pr.append("missing field %s" % k)
    if pr:
        return pr
    if res["schema_version"] != 2 or res["engine"] != "pytest" or res["status"] != "ok":
        pr.append("bad header")
    if bool(res["run_all"]) != bool(res["run_all_reasons"]):
        pr.append("run_all and run_all_reasons disagree")
    if res["run_all"] and set(res["selected"]) != set(universe):
        pr.append("run_all without the whole universe")
    if not res["run_all"]:
        grouped = set()
        for g in res["groups"]:
            if g["reason"] not in ("evidence", "safety") or not g["tests"]:
                pr.append("bad group %s" % g)
            grouped |= set(g["tests"])
        if set(res["selected"]) - grouped:
            pr.append("selected but in no group: %s" % sorted(set(res["selected"]) - grouped)[:3])
    t = res["time"]
    if not (0 <= t["share"] <= 1) or t["total_s"] < t["selected_s"] - 1e-6:
        pr.append("bad time %s" % t)
    return pr


def processes_left(pidfile):
    """Processes forked by the lingering test (their pids are written to `pidfile`) that are still alive."""
    import time
    try:
        with open(pidfile) as fh:
            pids = [int(x) for x in fh.read().split()]
    except OSError:
        return ["no pid file"]
    left = pids
    for _ in range(20):
        left = []
        for pid in pids:
            try:
                os.kill(pid, 0)
                left.append(pid)
            except ProcessLookupError:
                pass
            except PermissionError:
                left.append(pid)
        if not left:
            break
        time.sleep(0.25)
    return left


def make_repo(tmp, name):
    root = os.path.join(tmp, name)
    shutil.copytree(os.path.join(HERE, name), root)
    run(["git", "init", "-q"], root)
    run(["git", "add", "-A"], root)
    run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name], root)
    return root


def run_cases(root, bl, cases, universe):
    failures = 0
    for name, edits, must, mustnot, exp in cases:
        apply_edits(root, edits)
        out1 = run([sys.executable, TIA, "select", "--arena", root, "--baseline", bl, "--json"], root).stdout
        out2 = run([sys.executable, TIA, "select", "--arena", root, "--baseline", bl, "--json"], root).stdout
        res = json.loads(out1)
        problems = []
        strip = lambda s: re.sub(r'"seconds":[0-9.]+', '"seconds":0', s)  # noqa: E731
        if strip(out1) != strip(out2):
            problems.append("not deterministic")
        sel = set(res["selected"])
        # tests added only by the import check (one cheap test that loads a changed module) are not counted
        # against must-not-select
        sentinels = set()
        for r in res["safety_reasons"]:
            m = re.match(r"import check: (\S+) loads", r["detail"])
            if m:
                sentinels.add(m.group(1))
        for t in must:
            if t not in sel:
                problems.append("missing %s" % t)
        for t in mustnot:
            if t in sel and t not in sentinels:
                problems.append("unexpected %s" % t)
        if "run_all" in exp and res["run_all"] != exp["run_all"]:
            problems.append("run_all=%s" % res["run_all"])
        if "safety" in exp and len(res["safety"]) != exp["safety"]:
            problems.append("safety=%d" % len(res["safety"]))
        if "rule" in exp and exp["rule"] not in {r["rule"] for r in res["safety_reasons"]}:
            problems.append("no %s reason" % exp["rule"])
        if "class" in exp and exp["class"] not in {c["class"] for c in res["changed"]}:
            problems.append("no %s class" % exp["class"])
        problems += contract_problems(res, universe)
        status = "ok  " if not problems else "FAIL"
        failures += bool(problems)
        print("%s %-52s selected=%-2d precise=%-2d safety=%-2d %s" % (status, name, len(sel), len(res["precise"]),
                                                                   len(res["safety"]), "; ".join(problems)))
        if problems:
            print("     ", json.dumps({k: res.get(k) for k in ("selected", "safety_reasons", "changed")})[:1500])
        run(["git", "checkout", "-q", "--", "."], root)
        run(["git", "clean", "-fdq"], root)
    return failures, len(cases)


def store_cases(root, cfg, universe):
    """Commit-keyed store, --base, no-baseline (contract)."""
    failures = 0
    store = os.path.join(os.path.dirname(root), "store")
    out = json.loads(run([sys.executable, TIA, "baseline", "--arena", root, "--store", store, "--config", cfg],
                         root).stdout)
    c0 = run(["git", "rev-parse", "HEAD"], root).stdout.strip()
    checks = []
    checks.append(("baseline stored under the commit", os.path.exists(os.path.join(store, c0, "baseline.pkl"))
                   and out["commit"] == c0))
    sel = lambda *extra: json.loads(run([sys.executable, TIA, "select", "--arena", root, "--store", store, "--json",  # noqa: E731
                                         *extra], root).stdout)
    r = sel()
    checks.append(("clean tree selects nothing", r["selected"] == [] and not r["run_all"] and r["base"]["commit"] == c0))
    # commit a change on a branch; select against the base branch's merge base
    run(["git", "checkout", "-q", "-b", "feature"], root)
    edit(root, "pkg/core.py", "return a + b", "return b + a")
    run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "change"], root)
    write(root, "pkg/data/table.txt", "a 1\nb 3\n")   # plus an uncommitted edit
    r = sel("--base", "master") if run(["git", "rev-parse", "--verify", "-q", "master"], root, check=False).returncode == 0 \
        else sel("--base", "main")
    checks.append(("--base: committed + unstaged changes vs the merge base",
                   C + "test_add" in r["selected"] and C + "test_table" in r["selected"] and not r["run_all"]
                   and r["base"]["commit"] == c0 and r["base"]["ref"] in ("master", "main")))
    r = sel()
    checks.append(("no recording for HEAD: run_all no-baseline",
                   r["run_all"] and r["run_all_reasons"][0]["rule"] == "no-baseline" and set(r["selected"]) == set(universe)
                   and r["time"]["share"] == 1.0))
    p = subprocess.run([sys.executable, TIA, "select", "--arena", root, "--store", store, "--base", "nosuchref", "--json"],
                       cwd=root, capture_output=True, text=True)
    checks.append(("unknown --base ref: status error, exit 2",
                   p.returncode == 2 and json.loads(p.stdout)["status"] == "error"))
    empty = os.path.join(os.path.dirname(root), "store-empty")
    os.makedirs(empty, exist_ok=True)
    r = json.loads(run([sys.executable, TIA, "select", "--arena", root, "--store", empty, "--json"], root).stdout)
    checks.append(("empty store: run_all no-baseline, selected = test files, time present",
                   r["status"] == "ok" and r["run_all"] and r["run_all_reasons"][0]["rule"] == "no-baseline"
                   and set(r["selected"]) == {t.split("::")[0] for t in universe}
                   and r["time"]["share"] == 1.0 and r["time"]["total_s"] > 0))
    # durations missing from the recording: `time` is still present (estimated)
    import pickle
    bl2 = os.path.join(os.path.dirname(root), "baseline-nodur")
    shutil.copytree(os.path.join(store, c0), bl2)
    with open(os.path.join(bl2, "baseline.pkl"), "rb") as fh:
        B = pickle.load(fh)
    keep = sorted(B["duration"])[:2]
    B["duration"] = {t: B["duration"][t] for t in keep}
    with open(os.path.join(bl2, "baseline.pkl"), "wb") as fh:
        pickle.dump(B, fh)
    run(["git", "checkout", "-q", "-"], root)
    edit(root, "pkg/core.py", "return a + b", "return b + a")
    r = json.loads(run([sys.executable, TIA, "select", "--arena", root, "--baseline", bl2, "--json"], root).stdout)
    t = r.get("time") or {}
    checks.append(("durations missing: time estimated", r["status"] == "ok" and t.get("estimated_tests") == len(universe) - 2
                   and 0 < t.get("share", -1) <= 1 and t.get("total_s", 0) > 0))
    run(["git", "checkout", "-q", "--", "."], root)
    run(["git", "checkout", "-q", "feature"], root)
    for name, okk in checks:
        failures += not okk
        print("%s %s" % ("ok  " if okk else "FAIL", name))
    run(["git", "checkout", "-q", "-"], root)
    return failures, len(checks)


def build(root, tmp, py, name, extra=None):
    cfg = os.path.join(tmp, "cfg-%s.json" % name)
    c = {"python": os.path.abspath(py), "pytest_args": ["-p", "no:cacheprovider"]}
    c.update(extra or {})
    with open(cfg, "w") as fh:
        json.dump(c, fh)
    bl = os.path.join(tmp, "baseline-%s" % name)
    run([sys.executable, TIA, "baseline", "--arena", root, "--out", bl, "--config", cfg], root)
    with open(os.path.join(bl, "meta.json")) as fh:
        meta = json.load(fh)
    return cfg, bl, meta


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--xdist-python", default=None, help="interpreter with pytest-xdist: also test an xdist baseline")
    a = ap.parse_args()
    tmp = tempfile.mkdtemp(prefix="tia-selftest-")
    fails, total = 0, 0
    print("== toy")
    root = make_repo(tmp, "toy")
    cfg, bl, meta = build(root, tmp, a.python, "toy")
    assert meta["n_tests"] == len(ALL), meta["n_tests"]
    f, n = run_cases(root, bl, CASES, ALL)
    fails, total = fails + f, total + n
    f, n = store_cases(root, cfg, ALL)
    fails, total = fails + f, total + n
    print("== shapes")
    root = make_repo(tmp, "shapes")
    import time
    t0 = time.monotonic()
    pidfile = os.path.join(tmp, "lingering.pids")
    cfg, bl, meta = build(root, tmp, a.python, "shapes", {"env": {"TIA_SELFTEST_PIDFILE": pidfile}})
    secs = time.monotonic() - t0
    assert meta["n_tests"] == len(SH_ALL), (meta["n_tests"], len(SH_ALL))
    left = processes_left(pidfile)
    ok = secs < 120 and not left
    print("%s baseline terminates although a test leaves a forked process running (%.1fs, leftovers %s)" % (
        "ok  " if ok else "FAIL", secs, left))
    fails, total = fails + (not ok), total + 1
    f, n = run_cases(root, bl, SHAPES_CASES, SH_ALL)
    fails, total = fails + f, total + n
    # cold pass with every test file split into one-test chunks (forced): bounds and evidence must still hold
    print("== shapes, cold pass in both orders with forced chunking")
    cfg, bl, meta = build(root, tmp, a.python, "shapes-chunks", {"env": {"TIA_PY_COLD_TARGET": "0.0000001"},
                                                                  "cold_orders": 2})
    cold = meta.get("cold") or {}
    ok = (meta["n_tests"] == len(SH_ALL) and cold.get("children", 0) > 2 * cold.get("files", 0)
          and not cold.get("missing") and cold.get("two_orders"))
    print("%s chunked cold pass: %s children for %s files, missing %s" % (
        "ok  " if ok else "FAIL", cold.get("children"), cold.get("files"), cold.get("missing")))
    fails, total = fails + (not ok), total + 1
    # one-test chunks make every consumer compute the cached value itself: found by evidence, the rule may differ
    cc = [(c[0], c[1], c[2], c[3], {k: v for k, v in c[4].items() if k != "rule"}) for c in SHAPES_CASES[:3]]
    f, n = run_cases(root, bl, cc, SH_ALL)
    fails, total = fails + f, total + n
    print("== ext (compiled extension module, docstring readers, dynamic imports)")
    sroot = root
    root = make_repo(tmp, "ext")
    if not build_extension(root, tmp, a.python):
        print("FAIL cannot compile the test extension module (C compiler and Python headers needed)")
        fails, total = fails + 1, total + 1
    else:
        cfg, bl, meta = build(root, tmp, a.python, "ext")
        assert meta["n_tests"] == len(EXT_ALL), (meta["n_tests"], len(EXT_ALL))
        f, n = run_cases(root, bl, EXT_CASES, EXT_ALL)
        fails, total = fails + f, total + n
        # time limit: the result is run_all (rule time-limit) with the whole universe, exit 0
        edit(root, "cpkg/api.py", "return twice(x)", "return twice(x) + 0")
        p = subprocess.run([sys.executable, TIA, "select", "--arena", root, "--baseline", bl, "--json",
                            "--max-seconds", "0.000001"], cwd=root, capture_output=True, text=True)
        r = json.loads(p.stdout)
        ok = (p.returncode == 0 and r["status"] == "ok" and r["run_all"] and set(r["selected"]) == set(EXT_ALL)
              and "time-limit" in {x["rule"] for x in r["run_all_reasons"]})
        print("%s time limit reached: run_all, rule time-limit, whole universe" % ("ok  " if ok else "FAIL"))
        fails, total = fails + (not ok), total + 1
        run(["git", "checkout", "-q", "--", "."], root)
    print("== plug (initial conftest = pytest plugin of the repository, importing names)")
    root = make_repo(tmp, "plug")
    cfg, bl, meta = build(root, tmp, a.python, "plug")
    f, n = run_cases(root, bl, PLUG_CASES, PL_ALL)
    fails, total = fails + f, total + n
    print("== review projects (fallbacks after the independent safety review)")
    rv1 = None
    root = make_repo(tmp, "rv1")
    if not build_extension(root, tmp, a.python, RV_IMPL_C, "_impl"):
        print("FAIL cannot compile the test extension module (C compiler and Python headers needed)")
        fails, total = fails + 1, total + 1
    else:
        cfg, bl, meta = build(root, tmp, a.python, "rv1", {"cold_pass": False})
        f, n = run_cases(root, bl, RV1_CASES, RV1_ALL)
        fails, total = fails + f, total + n
        rv1 = root
    for name, cases, universe, extra in (
            ("rv2", RV2_CASES, RV2_ALL, {"env": {"PYTHONPATH": os.path.join(HERE, "rv_lib")}}),
            ("rv3", RV3_CASES, RV3_ALL, None), ("rv4", RV4_CASES, RV4_ALL, None)):
        root = make_repo(tmp, name)
        cfg, bl, meta = build(root, tmp, a.python, name, extra)
        f, n = run_cases(root, bl, cases, universe)
        fails, total = fails + f, total + n
    if a.xdist_python and rv1:
        # R8: a test's own program start inside an xdist worker is still recorded
        print("== rv1, baseline with pytest-xdist -n 2 (a test's own subprocess in a worker)")
        root = os.path.join(tmp, "rv1x")
        shutil.copytree(rv1, root)
        cfg, bl, meta = build(root, tmp, a.xdist_python, "rv1x", {"xdist": 2})
        xc = [(c[0].replace("R7", "R8 (xdist) R7"), c[1], c[2], c[3], c[4]) for c in RV1_CASES if c[0].startswith("R7")]
        f, n = run_cases(root, bl, xc, RV1_ALL)
        fails, total = fails + f, total + n
    if a.xdist_python:
        # baseline under pytest-xdist (the cold pass then runs in a separate serial invocation)
        print("== shapes, baseline with pytest-xdist -n 2 (%s)" % a.xdist_python)
        root = sroot
        cfg, bl, meta = build(root, tmp, a.xdist_python, "shapes-xdist", {"xdist": 2})
        ok = meta["n_tests"] == len(SH_ALL) and len(meta.get("workers", [])) >= 2 and meta["cold"]["children"] > 0 \
            and meta["cold"].get("two_orders")   # under xdist the cold pass runs both orders by default
        print("%s xdist baseline: %d tests, workers %s, cold children %s" % (
            "ok  " if ok else "FAIL", meta["n_tests"], meta.get("workers"), meta["cold"].get("children")))
        fails, total = fails + (not ok), total + 1
        # under xdist the main pass splits files over workers, so the consumer is found by evidence alone
        xc = [(c[0], c[1], c[2], c[3], {k: v for k, v in c[4].items() if k != "rule"}) for c in SHAPES_CASES[:3]]
        # starting the workers is not an unrecorded program: a modified file nothing read selects nothing
        xc += [c for c in SHAPES_CASES if c[0] == "modified non-code file nothing read"]
        f, n = run_cases(root, bl, xc, SH_ALL)
        fails, total = fails + f, total + n
    if not a.keep:
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        print("kept", tmp)
    print("%d/%d cases passed" % (total - fails, total))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
