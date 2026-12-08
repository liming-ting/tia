# tia-py — pytest test selection from one baseline run plus a static safety net

`tia-py` is the pytest engine of `tia`. It answers "which tests must run for this change?" for a pytest project.
It never runs tests during selection and never modifies the checkout. It implements `tia/CONTRACT.md`
(schema_version 2).

* **Evidence.** A baseline run of the full suite records, per test, which functions of the repository started
  executing and which repository files were opened or listed. A changed function body selects the tests that
  executed it; a changed data file selects the tests that read it.
* **Cross-test state.** The baseline also runs a *cold pass*: every test file once more in a fresh copy of the
  process (forked right after pytest start-up, before collection), collecting only that file and running its
  tests in reverse order. Evidence is the union of both runs. Where the runs disagree about which tests of a file
  executed a changed block, state crossed tests there (a cache, a memoised result, mutated module state): the
  tests of that file up to the last one that executed the block (in run order) are selected, or the whole file
  when the order is not known. With `cold_orders: 2` each file also runs in file order, and the selection starts
  at the first test that executed the block in that run (narrower, twice the cold-pass cost). A slow test file is
  split into contiguous chunks of its tests (balanced by recorded time, at most 8), each run in its own fresh
  process, so that one dominant file does not make the cold pass as long as that file. Tests that pass in the
  full run but fail in the cold pass are recorded as order-dependent and run with every code change.
* **Safety net.** Code that runs when a module is imported (module-level statements, class bodies, decorators,
  default values, imports/re-exports, `__all__`), code no test executed, new files and files the recording cannot
  attribute are handled by a static picture of who uses which name. When a name cannot be resolved, every test that
  can import the module is selected. Project/pytest/dependency configuration and environment changes select
  everything.
* **No-op.** Changes that leave the AST unchanged (comments, formatting) select nothing.

**Supported:** pytest **8 or newer**, Python **3.10 or newer** in the project environment (3.12+ is faster: the
recorder uses `sys.monitoring`), Linux or macOS (the cold pass needs `fork`), git. Nothing is installed into the
project. Unsupported versions make `baseline` stop with a clear message; anything `select` cannot reason about
gives `run_all` with a reason, never a silently small selection.

## Quick start

```bash
TIA=/path/to/tia/py/tia-py            # executable script, no installation

# 1. baseline at a clean commit (stored under <store>/<commit sha>/; several commits can share a store)
$TIA baseline --arena /path/to/checkout --store /path/to/store [--config myproject.json]

# 2. change things (commit on a branch, stage, edit, add files) and select against the base branch
$TIA select --arena /path/to/checkout --store /path/to/store --base origin/main --json > selection.json

# 3. run the selection (node ids, or whole test files for new test files)
python -m pytest $(python3 -c "import json;print(' '.join(json.load(open('selection.json'))['selected']))")
```

* The change is everything between the base commit (`git merge-base HEAD REF`, or `HEAD` without `--base`) and
  the working tree: commits since the base, staged and unstaged edits, untracked files that are not ignored.
* If the store has no recording for the base commit, the result is `run_all` with rule `no-baseline`.
* If `run_all` is true, run the full suite. If `selected` is empty, no test can be affected.
* Exit code 0 = a result (`status: ok`); 2 = `status: error` (run everything); 1 = bad command line.
* Phase 1 interface, still supported: `baseline --out DIR` and `select --baseline DIR` (base = `HEAD`; a different
  `HEAD` than the recording's gives `run_all`).

Both commands re-execute themselves under the project interpreter (`python` in the config, default
`.venv/bin/python` inside the checkout) so that the project's own syntax is parsed; set `TIA_PY_NO_REEXEC=1` to
disable. A recording is valid for its commit and installed environment: `select` runs everything if the installed
distributions differ from the baseline's.

### CI recipe (GitHub Actions, sketch)

```yaml
# on pushes to main: record the baseline of the new commit and keep the store (cache/artifact)
- run: tia-py baseline --arena . --store .tia-store
# on pull requests: restore the store, select, run
- run: tia-py select --arena . --store .tia-store --base origin/${{ github.base_ref }} --json > sel.json
- run: |
    if jq -e '.run_all or .status != "ok"' sel.json; then python -m pytest
    elif [ "$(jq '.selected|length' sel.json)" -gt 0 ]; then python -m pytest $(jq -r '.selected[]' sel.json); fi
```

### For coding agents

Call `select --json` after editing; read `groups` to see why each test is selected (`evidence` = the recording
links the test to the change, `safety` = a rule of the safety net). Never drop tests from a `run_all` result.

## Configuration (optional JSON file, all keys optional)

| key | default | meaning |
|---|---|---|
| `python` | `.venv/bin/python` | project interpreter, relative to the checkout or absolute |
| `pytest_args` | `[]` | arguments of your full-suite command after `python -m pytest` (test paths, `-p no:...`, `-o ...`); use the same arguments CI uses |
| `env` | `{}` | extra environment variables for the baseline run, merged over the environment `baseline` was started with (see "Environment of the baseline run") |
| `xdist` | `0` | run the main baseline pass with `-n N` (pytest-xdist must be installed in the project environment); 0 = serial. With xdist the cold pass runs as a second invocation that reuses the main pass's collection and durations (see "Large projects") |
| `timeout` | `7200` | seconds allowed for the baseline run |
| `cold_pass` | `true` | run the cold pass (see "Cross-test state"); `false` = no cold pass, then every test file with evidence for a changed block is selected whole |
| `cold_workers` | `0` | cold runs (one test file or chunk each, in its own forked process) at the same time; 0 = min(4, CPUs) |
| `cold_orders` | `0` | 0 = automatic: 1 with a serial main pass, 2 with `xdist` (under xdist a file's tests run in no fixed order, so the main pass cannot be relied on to disagree with the reverse cold run; the forward cold run does); 1 = reverse order only; 2 = also file order (narrower `cross-test-state` groups, twice the cold-pass cost) |
| `ignore` | `[]` | glob patterns of paths `select` ignores (e.g. generated files) |
| `docs` | `[]` | extra glob patterns treated as documentation when no test read them |
| `run_all` | `[]` | extra glob patterns that always select every test |
| `select_max_seconds` | `0` | wall-clock limit of one `select`; when it is reached the answer is `run_all` with rule `time-limit` (exit 0, `status: ok`). 0 = no limit. `select --max-seconds S` overrides it; the `tia` front end passes its own limit this way |

Glob patterns without `/` match a file name anywhere; patterns with `/` are anchored at the repository root and
`*` crosses directories. `select --config FILE` may add `ignore`/`docs`/`run_all` patterns and name the
interpreter; everything else comes from the recording. Example (`configs/networkx__networkx.json`):

```json
{"pytest_args": ["-p", "no:cacheprovider", "networkx"]}
```

Setting up a new project usually needs only `pytest_args` (copy them from the project's CI test command) and,
if the virtualenv is not `.venv` in the checkout, `python`.

The baseline run adapts a few things on its own, all for determinism: `-n 0` when pytest-xdist is installed
(serial even if `addopts` ask for workers) unless `xdist` is set; `-p no:randomly` when pytest-randomly is
installed; an empty `XDG_CACHE_HOME` (on-disk user caches would make a test's behaviour depend on earlier runs),
unless `env` sets one. Baseline cost on the development projects (small and medium suites, serial): 1.5-2.2x the
serial suite (main pass with recording plus the cold pass; see DEV_NOTES.md). The cold pass costs most on suites
made of many small, collection-heavy test files. For large suites see "Large projects" below.

**Termination.** pytest runs in its own process group (session). When it exits, when `timeout` expires, and when
`baseline` receives SIGTERM/SIGINT/SIGHUP, the whole group is killed, so processes left behind by tests (pool
workers, daemons, forked children) can neither keep the baseline waiting nor outlive it. The cold-pass coordinator
reads its work list with a length prefix and stops on its own when its parent is gone; each cold run has a deadline
(120 s + 10x the file's main-run time); a cold run that misses it is killed and its file is treated as having no
cold recording (whole-file widening).

### Environment of the baseline run

The pytest process gets the environment `baseline` was started with, then the config's `env` on top (each value
converted to a string; a key in `env` replaces the inherited value, nothing is appended). Then `baseline` sets:
`PYTHONPATH` = the tia directory prepended to the resulting `PYTHONPATH`; `XDG_CACHE_HOME` = a fresh empty
directory unless `env` names `XDG_CACHE_HOME`; `PYTHONDONTWRITEBYTECODE=1` unless already set; its own `TIA_PY_*`
variables; and, for the cold-pass invocation under `xdist`, `PYTEST_XDIST_WORKER_COUNT` = the number of cold runs
at the same time unless `env` names it. `select` does not use `env` and runs no project code; it compares the
installed distributions with the recording (a difference gives `run_all`, rule `environment`). Put in `env` what
your CI job sets (for example `{"OMP_NUM_THREADS": "1"}`), because the recording is only as good as a run of the
same suite in the same conditions.

### Large projects (thousands of tests, compiled extensions)

Recommended configuration (replace the test arguments with those of your CI command):

```json
{"pytest_args": ["-p", "no:cacheprovider", "--pyargs", "mypkg"],
 "python": ".venv/bin/python",
 "xdist": 4,
 "timeout": 10800,
 "select_max_seconds": 120}
```

* `xdist: N` runs the recorded main pass with N workers. The cold pass then runs as a second invocation that does
  not collect the suite again: it takes the test files, their order and their recorded durations from the main
  pass, so slow files are split into chunks and the slowest go first, `cold_workers` (default min(4, CPUs)) at a
  time. The recorded information is the same as with a serial baseline: every test is recorded in its worker, and
  every test file still runs once in a fresh process in reverse order.
* Costs measured on a 57,000-test suite with compiled extensions (416 s with 4 workers), on a shared 4-core
  machine: with the default `cold_orders` (2 under xdist) the `xdist: 4` baseline took 1,236 s (2.97x the
  4-worker suite; 524 cold children, 4 test ids missing from the cold pass). With `cold_orders: 1` it took 685 s and
  787 s in two builds (1.65x and 1.89x), but under xdist a single reverse cold order can miss state shared between
  tests of one file (see `cold_orders`), so 1 is only safe with a serial main pass. Before this version the
  baseline took 1,634 s with one cold order (3.9x), because the cold pass collected the suite again without
  durations and oversubscribed the CPUs. A serial baseline was not measured on this suite; expect at least the
  serial suite time plus the cold pass (on the small development projects the serial baseline costs 1.5-2.2x the
  serial suite). Baselines are built once per base commit (for example on every push to the main branch), not per
  change.
* `timeout` must cover both passes (the default 7200 s is enough for the suite above; raise it for longer suites).
* `select_max_seconds` bounds a selection. On the suite above, selections took 1.7-10.1 s (15 commits, 3 runs
  each, median 2.9 s; before the speed-ups of this version 3-600 s). A selection that hits the limit answers
  "run everything" (rule `time-limit`), which is safe.
* The store holds about 80 MB per recorded commit for such a suite; delete old commit directories as you like.
* If your test files share state through session-scoped caches of large data (downloads, fitted models), make sure
  the cache directory is set by `env` or the project defaults, as in CI.

Check after the first baseline: `meta.json` in `<store>/<sha>/` (see below) should show `pytest_rc` 0 or 1,
`cold.missing` 0 or close to it, and `outcomes` matching your usual run.

### Compiled sources (Cython, C/C++, Fortran, Rust)

The recording sees compiled extension modules only as modules being imported (it records, per test, the load of
each extension module of the repository: `.so`/`.pyd` files whose top-level package is a repository package). How a
change to a compiled source selects tests:

| changed file | selected |
|---|---|
| `.pyx` (Cython module) whose changes are confined to function bodies and docstrings, and whose module-level lines, class bodies and declarations are unchanged, no module-level line, class body or decorator mentions a function or class of the file (calls or not: `register("f", f)` hands it to other code), and no changed function is decorated | the users of every name of the extension module (static net over `ext:<module>`; any exported function may call the changed one), plus the tests that may have handed work to a process pool (see below) and the tests that started programs other than build tools, rule `compiled-names`; plus, when a docstring changed, the tests that executed code reading docstrings |
| any other `.pyx` change (module level, `cdef class` layout, `cimport` lines, function headers that change the module-level picture, templates `.pyx.tp`), and `.pyx` files that are added or deleted | every test that can import the extension module (static import closure + modules imported at baseline), rule `compiled-module` |
| `.pxd` (declarations) | the closure over every `.pyx`/`.pxd` that cimports it (and the `.pyx` of the same name), each handled as a module-level change: every test that can import those extension modules |
| `.pxi` / `include`d files, C/C++/Fortran sources and headers (`.c .h .cpp .hpp .cc .f .f90 .rs ...`) | the extension modules that reference the file (`include`, `cdef extern from`, `#include` in another compiled source of the repository, or a build file — `meson.build`, `setup.py`, `CMakeLists.txt` — in the same or a parent directory that names it): every test that can import those modules |
| a compiled source no extension module can be linked to | a native source (C, C++, Fortran, Rust) nothing references → handled like a non-code file (tests that read it; else the tests that started programs, rule `unread-file`); a Cython file whose module no test imported in the pytest process (or a referenced source whose modules were never imported) → the tests that started programs (rule `compiled-unloaded`: only another process can have loaded it); when no test started a program, everything (the mapping to modules may be what failed: top-level extension modules, shared sources named by a build file elsewhere) |
| comments or whitespace only | nothing (`noop`) |
| build files (`meson.build`, `meson.options`, `CMakeLists.txt`, `*.cmake`, `Cargo.toml`, `build.rs`, `setup.py`, `SConstruct`), checked before the compiled-source rules (a `build.rs` is not a Rust source) | everything (`global-config`) |

Safety argument: a compiled module's code runs only through the names it exports (or at its own import); when only
function bodies change, every test that can reach a changed function reaches it through a name the static picture
sees as a user of that name, or through a dynamic use that the rule covers by the import evidence. When anything
that runs at import or changes the module's layout changes, every test that imports the module is selected. The
rule does not hold when a module is reached without importing it in the pytest process (loaded by a program a test
starts): that is why sources of modules nobody imported select the tests that start programs. Nor does it hold
for code that runs in a **process-pool worker** (multiprocessing, concurrent.futures, joblib/loky, ...): the worker
is not recorded, and starting it (or reusing a running pool) is no spawn event, so a test whose only call of the
changed code happened in a worker is no recorded user (found by the ground-truth run on the 57,000-test suite: two
tests calling a changed Cython function through `n_jobs` workers). `compiled-names` therefore also selects the tests
that executed, in their own process, repository code that hands work to a pool: a function of a repository file
that uses a name the file imports from a process-pool library (`multiprocessing`, `concurrent.futures`, `joblib`,
`loky`, `billiard`, `pathos`, `dask`, `distributed`, `ray`, `mpi4py`, `ipyparallel`) or a method of a class whose
definition uses such a name (for example a project's subclass of `joblib.Parallel`), at session start and after the
last test excepted. Not covered: a pool library outside that list, and a pool the test reaches only through code of
a file that does not import the library (a pool object handed over by a fixture). The same gap exists for Python
code that runs only in pool workers (see Known limits). Rebuild the extensions before running the selected tests,
as you would before running any tests.

"Tests that start programs" leaves out one kind of program: a **build tool** (`ninja`, `make`, `meson`, `cmake`,
`cargo`, `scons`, `bazel`, `waf`, ...), for example the rebuild an editable install of a compiled project starts
when the package is imported. A build tool reads the inputs its build files declare, so for a changed file that no
build file of that tool names (neither its file name nor a longer tail of its path), and when no such build file
globs or lists directories, the build tool's start does not count. Without this, a project whose editable install
rebuilds at import would answer "run everything" for every modified data file nothing read. The exemption applies only
where the build tool started at session start or while a module was imported (an import-time rebuild); a test
that runs `make` itself may run anything its recipes run, so its tests are selected. Inside a pytest-xdist worker
every program start is a test's own (only the controller starts workers).

## Exit codes

| command | 0 | 1 | 2 |
|---|---|---|---|
| `tia-py select` | result printed, `status: ok` (a selection **or** `run_all`; read `run_all`) | bad command line | `status: error`: run everything |
| `tia-py baseline` | recording stored | failed (message on stderr) | — |
| `tia select` (front end) | selection | error: run everything | `run_all`: run everything |

An error result (`status: error`) always has `run_all: true`, `run_all_reasons: [{"rule": "error", ...}]`, an empty
`selected` and `time: null`: the caller runs the whole suite (an empty `selected` does not mean "nothing").

## What the store contains

`<store>/<sha>/baseline.pkl` (the recording, read by `select`), `meta.json` (summary for people), `pytest.log`
(and `pytest-cold.log` under `xdist`). Useful fields of `meta.json`: `run_seconds` (both passes), `pytest_rc`,
`n_tests`, `outcomes`, `workers`, `recorder` (`monitoring` on Python 3.12+, else `settrace`), and `cold`:
`enabled`, `children` (cold runs made), `missing` (**number of test files whose cold recording is missing**: the
cold run failed, timed out or was not reached; those files get whole-file widening in `cross-test-state`, which is
safe but wider; a high number means the cold-pass deadlines or the `timeout` are too short),
`order_dependent_tests` (tests that pass in the main run and fail alone; added to every code change).

## Output of `select --json` (schema_version 2, see tia/CONTRACT.md)

```json
{"schema_version": 2, "engine": "pytest", "status": "ok",
 "base": {"commit": "<sha of the recording>", "ref": "origin/main"},
 "granularity": "tests", "run_all": false, "run_all_reasons": [],
 "selected": ["tests/test_x.py::test_a", "tests/test_new.py"],
 "groups": [{"reason": "evidence", "rule": "executed-block", "path": "pkg/x.py", "unit": "f", "detail": "",
             "tests": ["tests/test_x.py::test_a"]}],
 "time": {"selected_s": 0.4, "total_s": 98.7, "share": 0.004},
 "changed": [{"path": "pkg/x.py", "class": "source"}],
 "precise": ["tests/test_x.py::test_a"], "safety": [],
 "safety_reasons": [{"path": "pkg/x.py", "rule": "load-level", "detail": "names: FOO", "added": 12}],
 "seconds": 0.8}
```

* `selected` = `precise` ∪ `safety` plus whole test files whose set of tests may have changed (new test files,
  module-level edits of a test file). Output is byte-identical for the same inputs except `seconds`.
* `groups`: every selected test is in at least one group unless `run_all` is true. `reason` is `evidence`
  (the recording links the test to the change) or `safety` (a rule of the safety net; a safety group lists only
  the tests it adds beyond the evidence). Rule names, by kind of evidence:

  | reason | rule | meaning |
  |---|---|---|
  | evidence | `read-changed-file` | **the test read the changed non-code file** (opened it with `open`/`io.open`/`sqlite3.connect`, in either baseline pass) |
  | evidence | `listed-changed-dir` | **the test listed the directory of an added/deleted non-code file** (`os.listdir`, `os.scandir`, `glob`, `Path.iterdir`) |
  | evidence | `executed-block` | the test executed the changed function/method/class block |
  | evidence | `test-function` | the changed block is the body of this test function |
  | evidence | `test-file` | the test file itself changed at module level or is new, so the whole file is selected |
  | evidence | `fixture-users` | the test used the changed fixture (or a fixture whose definition changed) |
  | safety | `cross-test-state` | tests of a file where the baseline runs disagree about who executed the changed block (state crossing tests) |
  | safety | `cross-test-state-file` | same, for tests that read the changed non-code file |
  | safety | `read-changed-file-at-import` | the changed non-code file was read while a repository module was imported: the tests that can use that module's import-time result |
  | safety | `load-level` | users of a name bound or mutated by changed import-time code |
  | safety | `uncovered` | changed code no test executed: users of the enclosing name |
  | safety | `unresolved-name` | a name the static picture cannot resolve: every test that can import the module |
  | safety | `new-file` | new modules/conftests: their importers or directory |
  | safety | `unread-file` | a modified non-code file nothing read and no configuration names: tests that started programs |
  | safety | `order-dependent` | tests that fail when their file runs alone; added to every code change |

  File-read rules ("a test read this changed file") are exactly these four: `read-changed-file`, `listed-changed-dir` (evidence) and `cross-test-state-file`,
  `read-changed-file-at-import` (safety, file reads attributed through state or imports). `unread-file` is the
  opposite case (nothing read the file). Every other rule is about executed or imported code.
* `run_all_reasons[].rule`: see below; a run-all rule also appears in `safety_reasons`.
* `run_all_reasons[].rule`: `no-baseline`, `environment` (installed distributions or base commit differ from the
  recording), `global-config` (project/pytest/dependency configuration, a file read at session start, a
  `run_all` pattern), `unknown-file` (added/deleted non-code file nobody read, or a modified one referenced by
  configuration), `load-level` / `unresolved-name` when the net reaches code that runs at session start or in a
  pytest plugin of the repository.
* `time` is always present when `status` is `ok`: durations recorded in the baseline's main pass (setup + call +
  teardown per test); `share` is `selected_s / total_s` (1.0 for `run_all`). A test with no recorded duration
  (not run to completion, xfail/skip without timing, or a recording without durations) is **estimated at the
  median recorded duration, or 1 s when nothing was recorded**; `estimated_tests` counts how many tests were
  estimated. A whole test file in `selected` counts all its recorded tests. For `no-baseline` the times come from
  the newest other recording in the store, with the same fallback. If the store holds no recording at all,
  `selected` lists the test files git knows (`test_*.py`, `*_test.py`), each estimated at 1 s.
* `changed[].class`: `source`, `test`, `noncode`, `config`, `ignored`, `noop`, `unknown`.
* On an internal error the output is `{"status": "error", "error": "...", "run_all": true, "selected": [], ...}`
  with exit code 2: run everything.
* `time_source` is added by the `tia` front end, not by the engine: `engine` when `time` comes from the engine
  (durations recorded at baseline), `front-end durations file` when the front end computed it from a durations
  file because the engine gave none.

## Rules in detail

| change | selected |
|---|---|
| function/method body executed by tests | those tests in any baseline run (evidence); test files where the runs disagree → the tests of the file up to the last executor (from the first executor of the file-order run with `cold_orders: 2`), or the whole file when the order is unknown (cross-test-state); executed while a test module was collected → all its tests; executed while a source module was imported → treated as an import-time change of that module |
| function header (decorators, signature, defaults) | tests that executed it + users of its name (safety) |
| docstring only (function, method or class) | tests that executed the function, tests that executed code reading `__doc__` (`inspect.getdoc`, `pydoc`, `doctest`), the file's doctest items, and always the users of its name: code outside the repository can read a docstring at test time without anything being recorded (`cmd.Cmd` help, click/typer help, pydantic schemas, numpydoc). Assigning or deleting `x.__doc__` is not a read |
| load-level statement of module M | users of every name the statement binds or mutates, plus objects mutated by in-repository callables it calls (2 levels); a user that reads it inside a function contributes the tests that executed that function; a load-level user continues the chain with the names it binds (`from m import a, b` continues only with the names bound to the changed object); test modules / conftests reached at load level contribute all their tests; plus one "import check" test |
| changed import line | only the names whose target changed, followed as above |
| changed star import, `__all__` | the names that appear/disappear, through star-import consumers |
| dynamic namespace use (`globals()`, `setattr(module, ...)`, `exec`) or interpreter-wide side effects (`sys.path`, `warnings.filterwarnings`, `os.environ`, ...) at load level | every test that can import M (static import closure + imports seen at baseline) |
| block no test executed | tests that executed the enclosing function; else users of the enclosing top-level name plus tests that executed any code of M |
| test file: test function body | its node ids; other functions → tests that executed them; anything at module level → the whole file |
| `conftest.py` | fixture bodies → tests that used them; fixture definitions → tests that requested the fixture; other load-level changes, hooks → every test in its directory |
| pytest plugin module of the repo, code run at session start | everything |
| non-code file | tests that opened it (either pass; reads after the last test do not count) or listed its directory (added/deleted files); documentation and CI-service files nobody read → nothing; a **modified** file nothing read and no configuration names → the tests that started programs (subprocesses) at baseline; added/deleted files nobody read → everything |
| `pyproject.toml`, `setup.cfg`, `tox.ini` | changes confined to sections pytest and the installed environment never use (e.g. `[project.urls]`, `[tool.black]`, `[flake8]`) → tests that read the file; otherwise everything |
| other configuration (`setup.py`, `pytest.ini`, the ini file the baseline used, requirements, lock files, ...) | everything |
| dynamic imports (`importlib.import_module`, `__import__`) | a recorded `importlib` site counts as a user of module M only if it ran in a context that imported M dynamically at baseline (for a module never imported dynamically: no recorded site); `__import__` sites always count |
| `from m import a` in a conftest or pytest plugin | the conftest's whole scope (everything for a plugin outside a conftest): pytest registers fixtures and hooks by scanning the conftest's namespace, so an imported name can be a fixture or hook without any static use. Reaching a changed module through a conftest's import ("every test that can import it") therefore means everything when the conftest is loaded at session start |
| new module | only through modules importing it (changed themselves); if its directory was listed at baseline → those tests |
| new test file / new conftest | the whole file / every test in its directory |
| deleted module | every test that can import it |
| any code change | plus the order-dependent tests (pass in the main run, fail when their file runs alone) |

## Files

* `tia-py` — command line wrapper; `tia_py/cli.py` — commands, commit-keyed store
* `tia_py/plugin.py` — pytest plugin used by `baseline` (recorder and cold pass; stdlib + pytest only)
* `tia_py/baseline.py` — runs the baseline, merges the recordings, builds the static picture
* `tia_py/static.py` — AST analysis (uses, bindings, mutations, AST diff)
* `tia_py/select.py` — selection rules, groups, time
* `configs/` — configs for the development projects; `selftest/` — two toy projects + `run_selftest.py`
  (`python3 selftest/run_selftest.py --python <interpreter with pytest> [--xdist-python <one with pytest-xdist>]`).
  Use an interpreter whose pytest plugins start no external program at session start other than
  system-information programs (`ldconfig`, `uname`, `lscpu`, ...): with one that does, the engine correctly
  treats every unread non-code file as possibly read by that program and selects everything, and the case
  "modified non-code file nothing read" then reports a failure that is a property of the interpreter, not of
  the engine. The `ext` project needs a C compiler and the interpreter's headers (it builds a tiny extension).

## Known limits

Assumptions the narrowings rest on (in one place):

* A recorded dynamic-import site (`importlib.import_module`) counts only for modules some process imported
  dynamically at baseline: sound if what the site imports depends only on recorded inputs (code, files read); a site
  whose choice depends on the environment, entry points or the network is not covered. Such a site that hands out
  a module only to some contexts still widens for state crossing tests (cache filled by another test).
* Opens made while pytest formats a captured warning are not recorded: `linecache` then holds the file without a
  recorded open, so a later `inspect.getsource` of it by a test is not seen (low risk).
* Pre-existing: a new module picked up by an optional `try: import_module(...)` site; entry-point plugins loaded
  by code outside the repository.
* Build tools started at session start or during an import read only the inputs their build files declare.
* Code that runs in process-pool workers is reached by a test through repository code that uses a pool API (see
  "Compiled sources"; Python changes: not covered).

* Evidence is function-level and per process. The cold pass covers state that crosses tests inside the pytest
  process (see DEV_NOTES "Cross-test state" for what it does and does not cover). State created before collection
  (session start-up, initial conftests) is shared by both passes; code that ran there counts as session-wide.
* Code run in subprocesses is not recorded (changes there fall to the safety net only if no test executed them
  in-process). This includes **process-pool workers** (multiprocessing, concurrent.futures, joblib/loky): a test
  whose only execution of a changed Python function happened in a pool worker is missed when other tests executed
  that function in-process. Compiled-source changes cover this case (see "Compiled sources"); Python changes do
  not yet. A modified non-code file nobody read selects the tests that started subprocesses. Not counted as
  such: pytest-xdist starting its workers (they are recorded themselves), programs that only report on the system
  (`lscpu`, `uname`, `nproc`, `getconf`, `sysctl`, `ldconfig`, `fc-list`, `pgrep`, `ps`, ...), and build tools for
  files their build files do not name (see "Compiled sources"). A program in that list started with a project
  file as its argument would be missed; none of them reads project files in normal use.
* Files read by C code without Python's `open` (C extensions using `fopen`) and existence checks (`os.stat`) are
  not recorded; that is why added/deleted non-code files nobody read select everything.
* Calls through objects whose class is never named are found through the code that created the object.
* Code that reads docstrings at import time and derives something other than another docstring from them is
  followed only through the name of the decorated or named function, not through arbitrary registries.
