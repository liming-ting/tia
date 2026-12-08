# tia-py development notes (Phase 1, Phase 2 and Phase 3)

> These are working notes from the development of the engine, kept because the code and the README refer to
> them. "Phase 0" to "Phase 3" are the rounds of the evaluation summarised in `../RESULTS.md`. Paths such as
> `harness/...`, `bench.../`, `results/...` and `$WORK/...` belong to the evaluation, which is not part of this
> repository, so the commands that use them cannot be run from here. The numbers in this file come from
> development sets, not from the blind tests.

Development set: the 78 Phase 0 changes of psf__black (38), fastapi__fastapi (20) and networkx__networkx (20).
All measurements come from 4 shared vCPUs. Every test-suite run happened under `flock $WORK/cpu.lock`.

## Results (harness/run_proto_py.py, then harness/score_proto_dev.py)

| project | changes | misses | mean skip | median skip | selections using safety | run_all | precise share of selected tests | select median / max | baseline run A / B (serial suite) | identical across 3 runs |
|---|---|---|---|---|---|---|---|---|---|---|
| psf__black | 38 | 0 | 0.623 | 0.837 | 11 | 0 | 0.86 | 0.34 s / 0.85 s | 57.3 s / 51.3 s (52.7 s) | 38/38 |
| fastapi__fastapi | 20 | 0 | 0.599 | 0.791 | 11 | 0 | 0.50 | 0.74 s / 1.80 s | 106.2 s / 109.6 s (103 s) | 20/20 |
| networkx__networkx | 20 | 0 | 0.951 | 0.995 | 5 | 0 | 0.80 | 0.25 s / 0.66 s | 111.0 s / 110.0 s (102 s) | 20/20 |
| all | 78 | 0 | 0.701 | 0.926 | 27 | 0 | | | | |

Baseline overhead is 1.0-1.1x the serial suite, plus 2-3.5 s of processing. That is far inside the 5x budget.
Runs 1-2 use baseline A and run 3 uses the independently rebuilt baseline B. All 78 changes gave identical
selections in all three runs.

The safety reasons that added tests:
* `load-level` "names: ..." (19 changes): changed module-level bindings, class bodies and re-exports.
* The import check (10 changes): one test each.
* "runs while importing" (6 changes, all fastapi): route-creation code executed while `docs_src` apps are
  imported.
* Docstring-only rules (7 changes): small additions.

For reference, testmon in Phase 0 scored: black 0.59 mean skip; fastapi 0.77 with 3 misses; networkx 0.945.

The low black and fastapi cases are hubs. They are mostly precise: core formatter functions executed by about
660 of 862 tests. Each fastapi change touches route creation, which runs while each test's app is imported.

## Baseline cost

The recorder uses `sys.monitoring` PY_START/PY_RESUME with `DISABLE`. On every context switch it calls
`restart_events()`, so each code object costs about one event per context. That gives block evidence per
context: session start, one test, a wider-scoped fixture setup, collection of a test module, or import of a
repository module. An audit hook records `open`, `os.listdir` and `os.scandir`. Listings made by importlib,
`_pytest` and `pluggy` frames are filtered out: that is import and collection machinery, not test behaviour.

Overhead was 1.0-1.2x the serial suite. Processing (merging the recordings plus the AST analysis of every
repository module) took 2-3.5 s.

## Rules added, and why

* **Block-level users for load-level changes. The rejected alternative was module-granular evidence(M).**
  - The design's first version selected every test that executed any code of a changed module M.
  - That is safe but made the black selections wide, because every test executes `black/linegen.py`.
  - Python binds names, and a load-level change affects only readers of the names it rebinds or the objects it
    mutates. So the net follows (module, name) to the user blocks and takes those blocks' evidence.
  - evidence(M) is kept for modules that read their own namespace dynamically (`globals()`, `getattr(module,...)`),
    for unknown modules, and for blocks no test executed.
* **Import alias tracking.** `from m import x as y` records `(U, y)` as a use as well. A changed import line
  then reaches readers that go through the alias. If only the import line changed, only the names whose target
  changed count. An import line naming several names would otherwise select readers of all of them.
* **Docstring-only changes.**
  - Python exposes a docstring only as `__doc__`; `inspect.getdoc`, `pydoc` and `doctest` build on it.
  - Selected: tests that executed the function, tests that executed code reading docstrings, and the file's
    doctest items. The whole file is added when the module is collected.
  - Code that reads docstrings at import time (decorators, doc builders such as a dispatch decorator copying
    `__doc__`) can reach this function only through its name. What it derives is bound to that name.
  - So the users of the name are added. The same happens for every decorated function, because a decorator from
    outside the repository may read the docstring unseen.
  - Rejected first version: it treated every module whose import ran a docstring reader as changed in an unknown
    way. In a project where every algorithm is wrapped by a docstring-reading decorator, that made every
    docstring edit select everything.
* **`doctest_namespace`.**
  - An autouse fixture doing `doctest_namespace["pkg"] = pkg` is a wildcard use of the package, executed by every
    test. Any changed export of the package therefore selected the whole suite.
  - pytest injects that dict only into doctest items' globals, so the use is recorded as `(pkg, "*doctest*")`.
    It contributes only doctest items: items whose class comes from `_pytest.doctest`, recorded by the plugin.
  - Older baselines without that record treat every test as a possible doctest.
* **Import check (sentinel).** For a changed module, the one test with the smallest node id whose collection
  loads the module is added. A module that no longer imports then fails visibly. The test is chosen by node id
  rather than duration, so it is identical across independently built baselines.
* **pyproject/setup.cfg/tox.ini narrowing.** Changes confined to sections that neither pytest nor the installed
  environment reads (project URLs, other tools' sections) select only tests that read the file.
* **Environment digest.** A hash of the dist-info and .pth names in the site directories. If it differs, select
  runs everything.

## Rejected or not done

* **Statement-granular import contexts.** Many fastapi selections are wide because route-creation code runs
  while every example app (`docs_src`) is imported. Attributing that execution to the importing statement
  would not narrow it, because the tests then use the app object the statement built. This is inherent: a change
  to route creation can affect every app.
* **Per-line evidence.** Not needed for the targets. Block evidence plus AST-diffed function bodies was enough.

## Weak spots

* (Phase 1) State that crosses tests (caches filled by an earlier test, module-level objects mutated by a test)
  is not attributed to the later test. Phase 2 addresses this with the cold pass, see "Cross-test state".
* Code that runs only in subprocesses is not recorded. Such code shows as "uncovered" and falls to the static net
  (users of the name plus tests that executed any code of the module).
* Docstring readers at import time that store derived data in registries, rather than in the decorated name,
  are followed only through the name.
* Calls through objects whose class is never named statically are found only through the code that created the
  object, which is block evidence of the creator.
* Hubs: a change to a core function every test executes (black's linegen, networkx's graph classes, fastapi's
  routing) selects most of the suite. That is correct, but it pulls the mean skip down.

# Phase 2 (development set: Phase 0 + Phase 1 changes of black, fastapi, networkx; Phase 1 changes of astroid)

Projects seen during development: **none** besides the development set (no extra smoke-test projects). The
self-test projects under `selftest/` are synthetic.

## Results before / after

Development set, Phase 1 tool ("before": the Phase 1 records) against this version ("after": the
`harness/p2_py_dev.sh` run of 2026-12-06, records in `$WORK/p2dev/py/sel0|sel1`).
* **Skip**: share of test time skipped (harness scoring). Phase 1 changes are split into failing and green.
* **Same 3 runs**: runs 1-2 use baseline A, run 3 uses the independently rebuilt baseline B.
* **Baseline** is seconds inside the lock.
  - "Before" serial = the Phase 1 serial time.
  - "After" serial = a serial run measured right after the dev run (`harness/p2_py_serial.py`), also inside the
    developer lock.
  - From midday on, up to three heavy jobs shared the 4 cores (load average 7-9), so every after-time is noisy.
    Compare selections and misses; a clean timing still has to be taken.

| set | project | n | misses before → after | skip mean/median, failing (P0: all) before → after | skip mean/median, green before → after | run_all before → after | same 3 runs before → after | baseline A / B (serial) before → after | select median / max (s) after |
|---|---|---|---|---|---|---|---|---|---|
| P0 | black | 38 | 0 → 0 | 0.623/0.837 → 0.620/0.837 | - | 0 → 0 | 38 → 38 | 59.9 / 53.7 (52.7) → 137.3 / 121.3 (66.5) = 2.07x / 1.82x | 0.52 / 1.32 |
| P0 | fastapi | 20 | 0 → 0 | 0.599/0.791 → 0.623/0.863 | - | 0 → 0 | 20 → 20 | 108.4 / 112.1 (103.2) → 261.5 / 257.6 (118.3) = 2.21x / 2.18x | 1.26 / 3.25 |
| P0 | networkx | 20 | 0 → 0 | 0.951/0.995 → 0.952/0.995 | - | 0 → 0 | 20 → 20 | 114.8 / 113.7 (101.9) → 243.4 / 212.3 (145.3*) = 1.67x / 1.46x | 0.45 / 0.90 |
| P1 | black | 34 | 0 → 0 | 0.384/0.177 → 0.380/0.177 | 0.672/0.958 → 0.677/0.951 | 3 → 3 | 22 → 34 | 58.1 / 57.9 (47.8) → as P0 | 0.27 / 1.87 |
| P1 | fastapi | 35 | 0 → 0 | 0.614/0.926 → 0.636/0.908 | 0.429/0.0 → 0.493/0.426 | 6 → 4 | 35 → 35 | 105.4 / 106.0 (100.7) → as P0 | 0.36 / 29.6 (12.2 after the memo fix) |
| P1 | networkx | 33 | 0 → 0 | 0.927/0.997 → 0.927/0.997 | 0.693/0.973 → 0.694/0.977 | 2 → 2 | 33 → 33 | 110.9 / 114.8 (107.5) → as P0 | 0.42 / 6.07 |
| P1 | astroid | 33 | **1 → 0** | 0.577/0.780 → 0.453/0.430 | 0.532/0.794 → 0.438/0.421 | 4 → 3 | 33 → 33 | 56.1 / 45.1 (42.2) → 93.1 / 96.0 (56.4) = 1.65x / 1.70x | 0.35 / 3.99 |

(*) the networkx serial run, like both baselines and the Phase 1 baselines, has one pre-existing failure
(`networkx/drawing/tests/test_pylab.py::test_edge_label_label_pos[-0.1]`).

* No new miss on any development-set change; astroid c32 (the failing regex-brain test) is now caught.
* All 213 changes give identical selections in runs 1-3.
* After the dev run, `callee_mutations` was memoised. Re-running all 213 selections on baseline A gave
  byte-identical selections; fastapi c19 went from about 30 s to 12 s.

## Cross-test state (work item 1)

**Problem.** On astroid c32 (`astroid/brain/brain_regex.py`) the failing test executed nothing of the changed
code in the baseline run: an earlier test of the same file had filled astroid's inference caches
(`functools.lru_cache`, `_cache` dicts of the manager), so the later test read cached results. Evidence is "who
executed the changed block"; a cache hit executes nothing. This is general: any memoisation, module-level cache,
singleton or mutated module state lets a later test depend on code that only an earlier test executed.

**Mechanism (no project knowledge).**
* After the main run, every test file is run once more in a process forked *before collection*, so no test of
  the session has run in it yet. Each run collects only that file and runs its tests in **reverse order**.
* Each run has a private capture, a fresh `XDG_CACHE_HOME`, and stdout/stderr redirected. Evidence is recorded
  exactly as in the main run.
* **Evidence** of a block = union of the runs. A test that only hit a cache in the main run executes the code when
  its file runs alone in reverse order: the last test of the file that needs a value runs first among those that
  need it, so it computes the value itself. That catches c32.
* **Detection**: in a test file, the set of tests that executed the block differs between the main and the cold
  run. Then state crossed tests there.
* **Widening**: the tests of that file from its start up to the last executor (in main-run order). Under the cache
  model, a test after the last test that needs the block does not consume its value.
* **Whole file** instead, when the order is not known (xdist main run) or the file has no cold recording (timeout,
  crash, collection differs).
* The widening also applies where the net reaches a user block (load-level changes followed into functions), to
  test bodies, conftest blocks and data-file reads (`cross-test-state-file`).
* **Order-dependent tests** (pass in the main run, fail in the cold run) are added to every change that touches
  code (`order-dependent`). Such a test depends on state from another test (often another file), so its
  block-level evidence is not trustworthy.
* **Chunks.** A file slower than `suite time / (2 x workers)` (at least 2 s) is split into contiguous chunks of its
  tests, balanced by main-run time (at most 8), each in its own fresh process. Black's `tests/test_format.py` is 83%
  of the suite; without chunks the cold pass lasted as long as that file. A chunk only removes earlier state, so it
  can add evidence but never remove any. The last executor over all chunks is still the last test that needs the
  block.
* **Optional second order** (`cold_orders: 2`): each file (chunk) also runs in file order. The widening then starts
  at the first executor of that run, because a test before the first test that needs the block cannot see state the
  block creates. I measured it and kept it off by default:
  - fastapi has 547 small test files, so two orders meant 1,094 cold processes, each paying for a fork, collection
    and the app import;
  - the fastapi baseline was 5.5x the serial suite under the shared machine load (it would be about 3x unloaded);
  - black was 2.5x;
  - its skip benefit on the development set was not measured. It can only remove tests that come before the first
    consumer inside a file that already shows cross-test state.
* **Runtime imports by pytest's machinery are not test behaviour.**
  - In a cold child, pytest sets up the package of the file at its first test and imports
    `<pkg>/tests/__init__.py`, and so the package, through `importlib.import_module`.
  - The recorder logged that as the test importing the package at runtime. A load-level change re-exported by the
    package then selected the first test of every test file: networkx P1 c03/c11/c20 went from 0.9+ skip to 0 under
    file-level scoring.
  - `import_module` calls made from pytest's collection and set-up modules (`_pytest.pathlib`, `.python`, `.main`,
    `.config`, `.doctest`, `.nodes`, `.runner`, `.fixtures`), pluggy or importlib are no longer recorded. This is
    the same rule the recorder already applied to directory listings.
  - `pytest.importorskip` (in `_pytest.outcomes`, called by tests) stays recorded.
* Workers: `min(4, CPUs)` by default. The main pytest process only waits during the cold pass.

**Covered:** in-process state that crosses tests *within a test file*, whatever the kind (caches, memoisation, lazy
module attributes, registries filled on first use, mutated module/class attributes, monkeypatching left behind).
Also state crossing files, *when* the consumer either fails alone (order-dependent) or computes the result itself
when its file runs alone (evidence from the cold runs).

**Not covered:**
* State created before collection (session start, `pytest_configure`, root conftests, plugins). It is identical
  in all runs, and code executed there counts as session-wide (run_all or load-level rules).
* State crossing test files where the consumer passes alone *and* executes nothing of the producer even alone,
  e.g. a value one file writes into a module global that another file only reads when present. The consumer's
  evidence then does not name the producer's block.
* On-disk state outside `XDG_CACHE_HOME` and the basetemp (files a test writes into the repository or `$HOME` for a
  later test), state in subprocesses or servers started by tests, and network state.
* Several fixtures at session/module scope set up once in the main run: their set-up evidence is recorded in
  `f:` contexts and given to every test that used the fixture, which is safe. But their *return values* computed
  from changed code are seen through fixture-users only.

**Cost.** Measured with the same baselines with the cold evidence switched off (`TIA_PY_DEBUG_NO_COLD=1`, a
development-only switch kept for this comparison):

Same baseline A, the selection with cold evidence ignored ("without") against the default ("with"), mean
skip over the changes (failing / green for Phase 1):

| project | set | without cold evidence | with (default) | lost skip | misses without → with |
|---|---|---|---|---|---|
| black | P0 | 0.623 | 0.620 | 0.003 | 0 → 0 |
| black | P1 | 0.386 / 0.679 | 0.380 / 0.677 | 0.006 / 0.002 | 0 → 0 |
| fastapi | P0 | 0.633 | 0.623 | 0.010 | 0 → 0 |
| fastapi | P1 | 0.641 / 0.493 | 0.636 / 0.493 | 0.005 / 0.000 | 0 → 0 |
| networkx | P0 | 0.955 | 0.952 | 0.003 | 0 → 0 |
| networkx | P1 | 0.927 / 0.694 | 0.927 / 0.694 | 0.000 / 0.000 | 0 → 0 |
| astroid | P1 | 0.577 / 0.578 | 0.453 / 0.438 | **0.124 / 0.140** | **1 → 0** (c32) |

* Astroid pays most, for a mechanism reason: it memoises inference everywhere (`lru_cache`, the manager's caches).
  In the main run most tests read cached results.
* When their file runs fresh, those tests execute the hub code themselves. For example, the tests executing c19's
  changed block go from 19 to 1,509.
* Those tests do depend on the cached result: a change there changes what they read. Dropping them is exactly
  what missed c32.

Extra baseline time: the cold pass took 29-34 s on astroid, 37-49 s on black, 50-67 s on networkx and
120-127 s on fastapi (all under shared load). Overall the baselines are 1.5x-2.2x the serial suite measured at the
same time, inside the 2.5x limit. Measured that way, the reverse-only default leaves about 0.3x of margin on
fastapi (547 small files, each re-collected in a fresh process).

## Run-all and very wide safety nets (work item 2)

Development-set changes that gave `run_all`, or a safety net adding more than half of the suite's tests
(Phase 1 tool; "after" = this version). Grouped by rule; each with whether it can be narrowed and why.

**`environment` + `global-config`: dependency manifests, lock files, installed distributions** (black c02, c03;
fastapi c12, c33; networkx c02; astroid c14, c24; fastapi c07, c18 also change `uv.lock`/dependency groups).
*Kept.* The brief says these stay run_all. Mechanism: a different installed distribution can change any code
path, and none of it is in the recording (code outside the repository is not attributed). A manifest edit
without an installed change is still a promise about the environment CI will install.

**`global-config`: pytest configuration** (black c07: `[tool.pytest.ini_options]`). *Kept.* Options, markers,
filterwarnings and plugins change collection and outcome of every test. Section-level narrowing already keeps
non-pytest sections (`[project.urls]`, `[tool.black]`) out of this rule.

**`global-config`: "read at session start"** (fastapi c02, c19, green). Before: the changed test files
were opened again after the last test (end-of-session code re-reading sources), and that context counted as
session-wide. Checked in the new baseline: `tests/test_parameter_extraction.py` (c02) and the five
`*request_body_limits*` / `test_form_limits.py` files (c19) are opened only in `e:` besides their own collection.
*Narrowed.* Reads after the last test now go into a context `e:` that does not count. Code that runs after every
test has finished cannot change a test outcome. Reads during start-up still count as session-wide: they can
configure every test.

**`load-level` reaching session start** (networkx c29, green: backend code executed by `pytest_configure` of the
root conftest). *Kept.* Code executed at session start can configure every test (here it registers the backends
every graph algorithm dispatches through). The recording cannot tell which tests depend on what it set up.

**`unknown-file`: non-code files nobody read** (astroid c13, green: `tbump.toml`, `towncrier.toml`; astroid c20,
failing: a deleted `.pyi` stub). *c13 narrowed, c20 kept.*
* A **modified** file that no in-process code opened and that no configuration names can reach a test only
  through a program a test starts (subprocess reads are not recorded). So the selection is the tests that started
  programs (`unread-file`).
* An **added or deleted** file can be seen without being opened: an `os.stat`/`os.path.exists`/import-system
  lookup (c20: astroid's stub lookup checks existence). The recorder does not see existence checks, so these stay
  run_all.
* c13 still selects many tests: `astroid/__pkginfo__.py` changes in the same commit, a load-level version
  string that every importer reads.

**Wide safety nets (> half the suite)**, all `load-level`, unresolved names, or code executed while modules are
imported:
* fastapi fixinv-8f57e88, planted-01/02/05, c03, c14, c31, c32;
* black fixinv-3aa7c1f, planted-04, c08, c09, c12, c14, c24, c26, c34;
* networkx c16;
* astroid c09, c12, c16, c26.

Two cases can be narrowed, by mechanism:
* `from m import a, b` consumers now continue only with the local names bound to the changed object (fastapi c31
  class: a re-export module importing many names).
* Data files read while importing are named `read-changed-file-at-import`.

The rest are inherent hubs:
* the changed name is read by code every test executes (black's `Mode`/`TargetVersion` feature sets, astroid's
  node classes and `__pkginfo__`);
* or it is executed while every example app is imported (fastapi route creation in `docs_src`).

The tests use objects built at import time from the changed code. A narrower selection would need value-level
data flow, which the recording does not have.

**After this version**
* **run_all**:
  - black c02, c03 (environment), c07 (pytest configuration);
  - fastapi c07, c18 (dependency groups + `uv.lock`), c12, c33 (environment);
  - networkx c02 (environment), c29 (session start);
  - astroid c14, c24 (environment), c20 (deleted stub).

  fastapi c02/c19 and astroid c13 no longer run everything.
* **Safety nets larger than half the suite**:
  - fastapi fixinv-8f57e88, planted-02, planted-05, c03, c14, c32;
  - black fixinv-3aa7c1f, planted-04, c08, c09, c12, c14, c24, c26, c34;
  - networkx c16;
  - astroid c09, c13, c16, c17, c19, c21, c26, c27, c30, c31.
* **Changes since before:**
  - fastapi planted-01, c31 narrowed by the `from`-import rule (0.21 → 0.89 and 0.23 → 0.97 skip);
  - fastapi c02 run_all → 0.43.
* **New on astroid**: the load-level and cross-test-state nets now include the users' cold evidence (the cache
  argument above). These are wider for the same reason c32 is now caught.

## Contract (work item 3)

Implemented: `baseline --store`, built in `<store>/.tmp-<sha>-<pid>` and renamed (atomic); `select --store
[--base REF]` with base = `git merge-base HEAD REF`. The change = base..working tree (commits, staged,
unstaged, untracked non-ignored). Missing recording → `run_all`/`no-baseline`; the universe comes from the
newest other recording, or else the git-known test files. `schema_version` 2, `groups` (every selected test is in a
group), `time` always present (missing durations estimated at the median, or 1 s; `estimated_tests`),
`run_all_reasons` (every rule that forced run_all). `--out` / `--baseline` still work. Exit codes 0 / 2 / 1.

## Scope and robustness (work item 4)

* `baseline` refuses Python < 3.10, missing pytest, pytest < 8 with a clear message (exit 2, `status: error`).
  `select` returns `run_all`/`environment` when installed distributions differ from the recording.
* Self-test project `selftest/shapes` covers src layout with `pythonpath`, a namespace package (no
  `__init__.py`), conftests at two levels, parametrised ids with spaces/brackets/unicode, doctests
  (`--doctest-modules`), unittest classes, a cache crossing tests, CI files, and a test that leaves a forked
  process behind.
* pytest-xdist: the main pass runs with `-n N` if configured. The cold pass then runs as a second serial invocation.
  Without the main-run order, widening is per whole file. Self-tested with `--xdist-python`.
* A custom pytest ini file (`-c`, `pytest.ini`, `.pytest.ini`) changed → run_all. `pyproject.toml`/`setup.cfg`/
  `tox.ini` keep the section-level narrowing.

## Termination (lead's finding 1)

`baseline` on black hung after pytest reached 100%. Cause: black's tests start process pools; those processes are
forked from the pytest process after the cold-pass coordinator was forked, so they inherited the write end of the
coordinator's pipe. The coordinator waited for EOF that never came (the pool workers lived on). Fixes:
* The message to the coordinator is length-prefixed, so it does not depend on EOF. The coordinator polls with a
  1 s timeout and exits when its parent has gone.
* pytest runs in its own session/process group. The whole group is killed after pytest exits, when the timeout
  expires, and when `baseline` gets SIGTERM/SIGINT/SIGHUP.
* Self-test: `selftest/shapes/tests/test_lingering.py` forks a child that sleeps 600 s. The self-test checks
  that `baseline` returns and that no process remains in the project directory.

## Development switches

`TIA_PY_DEBUG_NO_COLD=1` (ignore cold-pass evidence) and `TIA_PY_DEBUG_NETSTATE0=1` (no state widening inside the
net) exist only to measure the cost of the cross-test-state rules. They are never set by the tool.

## Weak spots after Phase 2

* **Cross-file state.** A consumer that passes alone and executes nothing of the producer even alone is not
  covered (see "Not covered").
* **Cost on cache-heavy projects.** On astroid the cold evidence costs 0.12-0.14 mean skip. That is the honest
  price of cache-masked dependencies, but it is large.
* **Cost on many small, collection-heavy files.** The cold pass re-collects every file in a fresh process
  (fastapi: 547 files, ~120 s of a ~260 s baseline). On a 2-CPU machine the ratio would exceed 2.5x on such a
  suite: lower `cold_workers` does not help, so `cold_pass: false` is the fallback, which turns
  `cross-test-state` into whole files with main-run evidence only.
* **Timing.** All Phase 2 timings were taken on a shared, loaded machine (three heavy jobs on 4 cores). A clean
  baseline/serial timing is still needed.
* **Whole-file entries.** A module-level edit of a test file selects the whole file, because new tests cannot be
  named. A harness that scores at file granularity whenever one whole-file entry is present then counts every file
  touched by the selection whole. Any extra test spread over many files then costs a lot: networkx c03/c11/c20
  scored 0.0 until the runtime-import filter, and score 0.98/1.00/0.89 now.
* **Selection time.** Large changes with many load-level names take seconds (fastapi c19: 12 s after the memo
  fix, 30 s before).
* **Subprocesses.** Code run in subprocesses is still not recorded.


# Phase 3 shakedown (py-s1: a 57,000-test suite with compiled extensions; engine 0.3)

The frozen tool (0.2) answered "run everything" for every real commit of the shakedown project, took 50-600 s per
selection, and its xdist baseline cost 3.97x the 4-worker suite. What really happened, what changed, and the
measurements follow. Nothing in the code names the project; every rule below is stated for any project.

## Causes of "run everything" and what changed

**1a. Files "read at session start".** Under pytest-xdist the controller process formats the warnings the workers
send back (`_pytest.warnings.warning_record_to_str` → `warnings.formatwarning` → `linecache` opens the source file
of the warning). That happens in the controller's run loop, which the recorder still counted as session start, so
66 ordinary package modules counted as "read at session start" and any change to them meant `global-config`.
Change: (i) in the xdist controller the run loop is recorded as "after the last test" (`e:`; the controller runs no
test, and executed code there still widens to global as before), and (ii) an `open` whose caller chain (12 frames)
contains pytest's `warning_record_to_str` is not recorded as a read. Safety argument: formatting a warning reads
the source line only to print it; the result goes into the warnings summary, never into a test's outcome.
Does not hold: a plugin that turns warning text into failures at session end (then the reads happen in the hook
that fails, which is still recorded). Self-test: "captured warning formatted from a source file is not a read of
it" (selects the editing tests, not the test that emitted the warning).

**1b. Docstring rule "code that reads docstrings".** (Partly withdrawn after the review: the users of the name are
added again for every docstring-only change (R3), and bound-name decorators count as external (R2); what remains
is that `__doc__` assignments are not reads, the attribute-chain fix and class docstrings compared as docstrings.) Three things made every docstring change global:
(i) load-level `__doc__` sites in modules no process imported (benchmark scripts); (ii) a descriptor that only
*writes* `func.__doc__` and runs while modules are imported (counted as a reader); (iii) a reader function that ran
while a third-party-style vendored module was imported. Each made the rule net over the class name, which reached
a pytest plugin conftest, hence global. Also `@staticmethod` counted as "decorated". Changes: assignments and
deletions of `x.__doc__` are not reads (`x.__doc__ += ...` is); a load-level reader counts only if its module was
imported at baseline and it can obtain the function object at import time (its module is the function's module or
in `load_reach`: load-level users of the name, following re-exports, star imports, functions that used the name
during that module's import, dynamic importers); a reader function counts as an import-time reader only if it
ran during the import of such a module (or at session start); decorators are judged one by one: repository
decorators are recorded code, and a fixed list of standard decorators (staticmethod, classmethod, property,
functools.wraps/cache/..., abc, typing, dataclasses, contextlib, enum.unique, pytest.fixture/mark, ...) at most copy
the docstring; any other external decorator still nets over the name. Safety argument: a docstring is visible only
as the function object's `__doc__`; code can see it only by holding that object, and at import time it can hold
it only through the import graph followed by `load_reach`. Does not hold: code that obtains function objects
without naming them (gc, walking `sys.modules` from an unrelated module at import time) - such code is a dynamic
namespace use and already widens. Found on the way: the static analysis did not see docstring reads inside
attribute chains (`f.__doc__.split()`, `pydoc.render_doc(...)`, `doctest.testmod(...)`); fixed (this was a
possible miss in 0.2). Self-tests: staticmethod docstring; unknown class decorator; import-time reader that
reaches / cannot reach the function.

**1c. "Names of a test module used elsewhere".** The static net adds every dynamic-import site (20 in the project:
estimator discovery, a vendored module-cloning helper, ...) as a user of every module, so a module-level change of
a test module expanded to everything. Change: `importlib.import_module` calls are recorded at baseline with what
they imported; for a module that no process imported dynamically at baseline, only unrecorded sites (`__import__`)
count. Safety argument: a recorded site that never imported module M (which existed at baseline) imports M after
the change only if what the site computes changes, and that needs a change to code the site executes or files it
reads, which the site's own rules see. Does not hold: a site whose module list depends on something unrecorded
(environment, network); `__import__` sites and recordings without this information keep every site. The same
narrowing now applies in `reach` (every test that can import a module). Self-tests: test-module load level with a
dynamic importer that never imported it (narrow); source module that was imported dynamically (wide).

**1d. `.pyx` files classed as non-code, giving unread-file → run_all.** The editable install of a compiled project
starts a build tool (`ninja`) when the package is imported, at session start; "tests that start programs" was
therefore global, and every changed compiled source (non-code, nothing read it) became run-all. Changes: a policy
for compiled sources (below), and build tools are told apart from other programs: their spawns are recorded with
the program name, and for a file no build file of that tool names (and no build file globs) a context whose
programs are all build tools is left out. Safety argument: a build tool started during the session reads the
inputs its build files declare; installation steps that copy directories run at install time, not while tests
run. Does not hold: custom build commands that read undeclared files (a generator script reading a data file it
does not declare). Self-tests: data file no build file names (left out) and data file a build file names (its
tests: all).

## Compiled sources (policy)

See README "Compiled sources" for the table. In short: the recording now records, per context, the loads of the
repository's extension modules (`ext:<module>` pseudo-modules in the static picture, linked to the users of the
module's names). A `.pyx` change confined to function bodies/docstrings (module-level lines, class bodies,
declarations and cimports unchanged, no changed line calls a local function at import) selects the users of every
name of the extension module (`compiled-names`); every other Cython change, `.pxd`, `.pxi`, C/C++/Fortran/Rust
sources and headers select every test that can import the modules built from them (closure over `cimport`,
`include`, `cdef extern from`, `#include` and build files that name the file: `compiled-module`); a source linked
to no module the baseline loaded selects the tests that start programs (`compiled-unloaded`); a native source
nothing references is treated as a non-code file; build files (meson.build, CMakeLists.txt, Cargo.toml, ...) are
configuration (everything). Safety argument: compiled code runs only through the module's names or at its import;
when anything that runs at import or the layout changes, every importer is selected. Does not hold: a module loaded
only by a program a test starts (covered by `compiled-unloaded` and the spawn rule) and C code reached through a
function pointer handed over by another extension (covered only through the importers of that other module, if
it cimports the changed one).

## Other changes found on the shakedown

* **Class docstrings** were part of the class body, so editing a class docstring was a load-level change of the
  class and netted over its name (on the shakedown project: every estimator, through a plugin conftest, i.e.
  run-all). Class docstrings are now compared like function docstrings (`doc_change`, kind "class"): the
  readers of docstrings, the import-time readers that can reach the class, the file's doctest items, and the users
  of the name when the class (or an enclosing class) has a decorator from outside the repository. Self-test:
  "class docstring".
* **Dynamic users narrowed by context.** A module that was imported dynamically at baseline (here: one test imports
  every extension module) kept every dynamic-import site as a user. Now a recorded (`importlib`) site inside a
  function counts only if it ran in a context that dynamically imported the module; for import-time reachability
  (`load_reach`, the docstring rule) a recorded site counts only if the module was imported dynamically while
  another module was being imported. Safety argument as for 1c. Load-level sites and `__import__` sites are kept.
* **Dynamic-import sites restricted to their importing contexts** (plus cross-test state, review R6). When module M was imported dynamically at
  baseline, a recorded site inside a function contributes only the contexts in which M was imported dynamically
  (`_dyn_restrict`), not its whole evidence. On the shakedown project a vendored module-cloning helper runs during
  the import of dozens of modules; through it, a `.pyx` body change spread over every module's namespace and ended
  at session start. Safety argument as for 1c: in any other context the site imported something else, and what it
  imports does not depend on M's content. Self-test: "source load level: module imported dynamically at baseline"
  (the same site importing another module in another test is not selected).
* **Cold pass in both orders under xdist (found by the self-test, a possible miss in 0.2).** State crossing tests
  is found where runs disagree about who executed a block. With a serial main pass the file order is the opposite
  of the reverse cold run; under xdist a file's tests are spread over workers and can, by chance, agree with the
  reverse cold run, and then nothing is widened (the xdist "cache filled by an earlier test" shape failed once in
  three runs). `cold_orders` now defaults to automatic: 2 (reverse and forward) under xdist, 1 when serial. Cost:
  the cold pass doubles (see the baseline table).
* **Pure imports in conftests and plugins (withdrawn after the review, R1).** `from m import a` in a conftest or pytest plugin of the repository
  binds a name and runs no code of `m.a`; the net now continues with the bound name inside that file (its hooks
  and load-level uses still widen to its scope or to global, fixtures contribute the tests that used them) instead
  of answering global at once. The same is done in `reach` ("every test that can import M"): every conftest is
  loaded at session start, so reaching one through its import of M used to mean "everything"; a plain import
  statement now contributes the net over the names it binds. Statements that call, mutate or star-import keep the
  wide answer. Self-tests: "conftest imports a name and uses it in a fixture / at load level", the `plug` project
  (initial conftest), and the compiled-module cases of `ext` (a conftest imports the module that imports the
  extension).
* **Selection time.** Profile of the slowest shakedown selection (cd3a99f5, 38 changed files, 269 s under the
  profiler): 134 s in `net` itself and 161 million `expand` calls (the same function sites expanded again for
  every name and every changed file), 31 s in `diff_module`, mostly `copy.deepcopy` of whole function bodies to
  build header skeletons. Changes: block evidence is expanded once per block and memoised (`_evx`), a site is
  visited once per net; skeletons are built by a non-copying walk (`_skel`, checked identical to the old dumps on
  400 files); nets stop as soon as they reach global; `read_old`/`read_new` and `tests_under` are memoised. The
  time limit is an option (`select_max_seconds`, `select --max-seconds`); on expiry the answer is run-all with rule
  `time-limit` (status ok, exit 0), and the front end passes its remaining time.
* **Process-pool workers (found by the ground truth: two misses, fixed for compiled sources).** The planted
  `.pyx` change (a function body of a Cython module) selected the users of the module's names; two dictionary-
  learning tests that reach the changed function only inside `n_jobs` workers failed and were not selected. Pool
  workers are not recorded, and starting a loky/multiprocessing worker raises no audit event that the recorder
  counts as a spawn (`_posixsubprocess.fork_exec` has none; reusing a running pool sends work over a pipe). Change:
  `compiled-names` also selects `pool_tests()` - the tests that executed, outside session start/end, a function of
  a repository file that uses a name imported from a process-pool library (POOL_LIBS), or a method of a class whose
  definition uses one (a project's `Parallel` subclass) - and the tests that started programs other than build
  tools (`spawn_tests(runs_code=True)`). Safety argument: to run code in a pool a test must submit it, and the
  submitting call runs in the test's process; the rule takes every repository function that touches a pool API
  (and every method of a pool wrapper class) as a possible submitter. Does not hold: a pool library outside the
  list, or a pool object reached through code in a file that does not import the library (a fixture handing over a
  pool; such a test still executes the pool's `submit`, but that is library code, not recorded). Cost on the
  suite: the planted change went from 0.21 to 0.72 of the suite time (no miss), `798630b1` from 0.10 to 0.72.
  Self-test: "compiled: Cython function body (users of the module's names, and tests that used a process pool)"
  (`tests/test_pool.py` calls a Python wrapper of the extension only inside a `ProcessPoolExecutor`; the tests that
  neither use the names nor a pool stay unselected). The same gap exists for Python function bodies that run only
  in pool workers; it predates this phase and is not closed (README "Known limits").
* **xdist baseline cost.** The cold-pass invocation under xdist collected the whole suite again, had no durations
  (no chunking, no slowest-first order, the minimum 120 s deadline: 14 files timed out) and each of its 4 parallel
  children sized its BLAS/OpenMP thread pools for all CPUs (the project's conftest reads
  `PYTEST_XDIST_WORKER_COUNT`). Now the cold invocation skips collection and takes the files, their order and
  durations from the main pass (the controller's collection order is recorded), and sets
  `PYTEST_XDIST_WORKER_COUNT` to the number of parallel cold runs unless `env` sets it. The xdist controller's run
  loop is recorded as "after the last test", and pytest-xdist starting its workers is no longer an unrecorded
  program (it made "tests that start programs" global for every xdist baseline).

## Fallbacks after the independent safety review (R1-R9)

An independent reviewer read the Phase 3 diff for ways a change could be missed and confirmed four misses on toy
projects. Every item falls back to the wider behaviour; nothing was narrowed in exchange. The toys are self-test
projects `rv1`-`rv4` (one case per item, named "R<n> ...").

| item | narrowing | fallback | self-test |
|---|---|---|---|
| R1 | `from m import a` in a conftest/plugin continued the net with the bound name (net and reach) | both branches removed: the conftest's scope / everything again (pytest registers fixtures and hooks by scanning the namespace) | rv3 "R1 conftest imports a fixture" |
| R2 | a decorator whose first name is bound in the module counted as repository code | removed: only decorators that resolve to a repository module count (a method of an external object, `@cli.command()`, is external) | rv2 "R2 decorator = method of an external object" |
| R3 | users of the name only for load-level readers that can reach the object (`load_reach`) | the users of the name are always added for docstring-only changes (code outside the repository reads docstrings at test time) | rv4 "R3 docstring read at test time" |
| R4 | `compiled-names` when module initialisation calls no local function | also wide when module-level lines, class bodies or decorators mention any local name, or a changed function is decorated | rv1 "R4 compiled: local function handed to a registry" |
| R5 | compiled-source dispatch before the configuration check (`build.rs`) | configuration and build files are checked first | rv1 "R5 build file in a compiled language" |
| R6 | restricted dynamic-import sites skipped `state_tests` | `state_tests` added (no cold recording: the whole file) | rv1 (cold pass off) "R6 restricted dynamic-import site" |
| R7 | build tools left out in every context | only at session start / module loads (import-time rebuilds) | rv1 "R7 a test runs a build tool" |
| R8 | xdist worker-start frames check in every process | only in the controller (`PYTEST_XDIST_WORKER` unset) | rv1 under `-n 2` "R8 (xdist) R7 ..." |
| R9 | `compiled-unloaded` could select nothing | nothing to select: run everything | rv4 "R9 compiled source of no module" |

## Phase 3 results (py-s1, final code)

Baseline (`xdist: 4`, `cold_orders` automatic = 2): 1,236 s wall = 2.97x the 416 s 4-worker suite (524 cold
children, 4 test ids missing from the cold pass). Earlier builds with one cold order: 685 s (1.65x) and 787 s
(1.89x); the frozen tool: 1,634 s (3.9x). Store: about 80 MB.

Shakedown, frozen tool (0.2): all five commits run everything, 50-600 s per selection.

### Shakedown and fresh commits: before / after the review fallbacks

"Before" = the code reviewed (8341758; shakedown: one engine run, fresh: front end run 1); "after" = final code,
front end, three runs on a shared clone of the checkout at the base. Tests lost = tests selected before and not
after (0 when "after" runs everything).

| set | commit | before | share before | after | share after | tests lost | run-all rules after | engine s | front-end s (max of 3) | same 3 runs |
|---|---|---|---|---|---|---|---|---|---|---|
| shakedown | 92040160 | narrowed | 0.026 | narrowed | 0.026 | 0 | - | 1.66 | 1.73 | True |
| shakedown | 6e8a62e1 | run_all | 1.000 | run_all | 1.000 | 0 | compiled-module,load-level | 5.38 | 6.25 | True |
| shakedown | cd3a99f5 | narrowed | 0.765 | narrowed | 0.975 | 0 | - | 8.98 | 9.64 | True |
| shakedown | c8f54825 | narrowed | 0.254 | run_all | 1.000 | 0 | load-level | 2.27 | 4.19 | True |
| shakedown | 7f06b4b7 | narrowed | 0.331 | narrowed | 0.950 | 0 | - | 2.14 | 2.51 | True |
| fresh | 1a5ffa0f | narrowed | 0.184 | narrowed | 0.936 | 0 | - | 2.87 | 3.04 | True |
| fresh | 79129f1a | run_all | 1.000 | run_all | 1.000 | 0 | load-level | 3.78 | 3.99 | True |
| fresh | 03e5fe64 | run_all | 1.000 | run_all | 1.000 | 0 | compiled-module,load-level | 9.67 | 10.10 | True |
| fresh | 1c4b351c | run_all | 1.000 | run_all | 1.000 | 0 | global-config,load-level,uncovered,unknown-file,unread-file | 2.19 | 2.59 | True |
| fresh | 278109c9 | narrowed | 0.058 | narrowed | 0.058 | 0 | - | 1.86 | 1.96 | True |
| fresh | 45409a53 | narrowed | 0.655 | narrowed | 0.961 | 0 | - | 2.15 | 2.38 | True |
| fresh | 3a7acbc0 | narrowed | 0.656 | narrowed | 0.961 | 0 | - | 3.10 | 3.32 | True |
| fresh | 08c59a9e | narrowed | 0.176 | narrowed | 0.936 | 0 | - | 2.78 | 2.92 | True |
| fresh | 9fb76592 | narrowed | 0.177 | narrowed | 0.177 | 0 | - | 2.05 | 2.29 | True |
| fresh | 798630b1 | narrowed | 0.101 | narrowed | 0.934 | 0 | - | 2.23 | 2.48 | True |

Summary over the 15 commits: run everything 4 before, 5 after; mean share selected 0.492 before, 0.794 after; tests lost 0 everywhere; front-end seconds max 10.1, median 2.9 (each at most 60 s, typical at most 30 s); identical in 3 runs: all. The widening comes from R3 (docstring changes: users of the class name, global on c8f54825 through estimator discovery), R1 (modules reached through a conftest loaded at session start: its whole scope, about 0.94 of the suite here) and the process-pool rule for `.pyx` bodies.


### Ground truth (full 4-worker runs; failures re-run serially; selections recomputed with the final code)

| change | newly failing tests | missed with 8341758 | selection 8341758 (share) | final selection (share) | missed, final |
|---|---|---|---|---|---|
| planted: module-level list entry removed (stop words) | 0 | 0 | 0.185 | 0.938 | 0 |
| planted: attribute removed from a class docstring | 1 | 0 | 0.302 | 0.986 | 0 |
| planted: data file row changed (iris.csv) | 16 | 0 | 0.281 | 0.281 | 0 |
| planted: `.pyx` function body (`0. <` to `0. <=`) | 388 | **2** (test_dict_learning: `lassocd_readonly_data`, `reconstruction_parallel`, reached only in joblib workers) | 0.212 | 0.977 | 0 |
| reversed 798630b1 (compiled, `_cd_fast.pyx`) | 0 | 0 | 0.101 | 0.934 | 0 |
| reversed 1a5ffa0f | 0 | 0 | 0.184 | 0.936 | 0 |
| reversed 08c59a9e | 0 | 0 | 0.176 | 0.936 | 0 |

The two misses led to the process-pool widening of `compiled-names` (above). The GT harness first parsed coloured
pytest output (failures not seen); the planted runs were re-evaluated from the logs with colour codes stripped, and
the later runs used `--color=no`.

### Development set (final code, harness run_proto_py + p2_py_score; reference = Phase 2 final)

| phase | project | changes | misses (any run) | identical 3 runs | mean skip ref -> final | run-all ref -> final | selection s median/max |
|---|---|---|---|---|---|---|---|
| phase0 | fastapi__fastapi | 20 | 0 (0) | 8/20 | 0.623 -> 0.623 | 0 -> 0 | 0.64/1.06 |
| phase0 | networkx__networkx | 20 | 0 (0) | 20/20 | 0.952 -> 0.952 | 0 -> 0 | 0.36/0.61 |
| phase0 | psf__black | 38 | 0 (0) | 38/38 | 0.620 -> 0.598 | 0 -> 0 | 0.30/0.75 |
| phase1 | fastapi__fastapi | 35 | 0 (0) | 20/35 | 0.607 -> 0.619 | 4 -> 4 | 0.34/5.59 |
| phase1 | networkx__networkx | 33 | 0 (0) | 33/33 | 0.877 -> 0.877 | 2 -> 2 | 0.36/2.56 |
| phase1 | psf__black | 34 | 0 (0) | 34/34 | 0.450 -> 0.450 | 3 -> 3 | 0.24/0.97 |
| phase1 | pylint-dev__astroid | 33 | 0 (0) | 33/33 | 0.450 -> 0.487 | 3 -> 3 | 0.28/1.97 |

* No misses. Run-all counts unchanged.
* psf__black Phase 0: mean skip 0.620 -> 0.598 (0.022 lower, just over the 0.02 allowed): one change
  (fixinv-c403250, a docstring edit) went from skip 0.953 to 0.160 because docstring-only changes now always select
  the users of the name (review R3). Before the review fallbacks the same set scored 0.620.
* fastapi: not identical in 3 runs (8/20, 20/35). The engine is deterministic per recording; the harness's third
  run uses the second baseline, and the two baselines differ in one order-dependent test
  (`test_custom_docs_ui/test_tutorial002.py::test_swagger_ui_html`: its outcome differed between the main run and
  the cold pass in baseline A only, built under load). Every affected change selects that one test in runs 1-2 and
  not in run 3; nothing else differs. Not rebuilt for lack of time.
* pylint-dev__astroid Phase 1: mean skip 0.450 -> 0.487: narrower on seven changes (brain modules and version
  module), from the dynamic-import narrowing (recorded `importlib` sites count only where they imported the module),
  with no miss.
* Selection time: at most 10.1 s per selection on py-s1 (median 2.9 s), at most 5.6 s on the development set.
