# tia-vitest — test impact analysis engine for Vitest

Given a change in a Vitest project, `tia-vitest select` names the test files that must run. It
uses a recording made by one instrumented full Vitest run at the base commit. No model, no
network, no project-specific logic, deterministic output. It implements `tia/CONTRACT.md`
(schema_version 2) and keeps the Phase 1 flags and fields.

Engine version 0.2.0 (Phase 3). Supported scope: Vitest >= 4 (tested with 4.1, 5.0 and 5.1; Vitest 3 is tolerated with a warning, older versions are refused), Node.js >= 20 (tested with 22 and 24), git,
default (non-browser) environments: `node`, `jsdom`, `happy-dom`, custom node environments; pools
`forks`, `threads`, `vmThreads`, `vmForks`; Vitest type-check test files (`typecheck.enabled`,
`*.test-d.ts`) with the `tsc` checker (other checkers: wide fallback, see "Type-check test files"). Outside this scope `baseline` fails with a clear error
(Vitest < 3, Node < 20, no data produced, no test files found), and `select` degrades to `run_all` with a reason —
never to a silently small selection.

## Setup (once per machine)

```bash
cd tia/vitest
npm ci --legacy-peer-deps        # typescript, esbuild, picomatch, @jridgewell/trace-mapping
```

Cost: the baseline is one instrumented full run. Measured on large suites at the same number of
workers: 1.8x to 2.3x the plain run (typescript-eslint 148 s -> 265 to 336 s on a shared machine,
mermaid 1705 s -> 3817 s); CPU-heavy tests slow down most (block coverage counts every executed
block). Small suites pay a fixed start-up cost on top. Plan the time limit at 2.5x the plain run; the
default (6 h) covers suites up to about 2.4 h. `select` takes about 0.2 to 1 s (a tsconfig change adds
a re-transform check of 3 to 10 s).

The project needs `node_modules/.bin/vitest` (Vitest installed) but **not** `@vitest/coverage-v8`:
the engine brings its own coverage provider. Nothing is installed into the project; during the
baseline run a one-line shim is written to `node_modules/.tia-vitest/` and removed afterwards.

## Commands

```bash
# one instrumented full run at the clean HEAD, stored under <store>/<commit sha>/
node tia/vitest/bin/tia-vitest.mjs baseline --arena /path/to/repo --store /path/to/store [--config my.json]
# tests to run for the change between the base commit and the working tree
node tia/vitest/bin/tia-vitest.mjs select --arena /path/to/repo --store /path/to/store [--base origin/main] --json
```

* `baseline` refuses a dirty work tree. Several commits can live in one store.
* `select` never runs tests and never modifies the checkout. Base commit = `git merge-base HEAD REF`
  with `--base REF`, otherwise `HEAD`. The change = everything that differs between the base commit
  and the working tree (commits since the base, staged, unstaged, untracked-not-ignored files).
  No recording for the base commit ⇒ `run_all` with rule `no-baseline` (the universe is taken from
  the most recent recording in the store, if any).
* Phase 1 flags still work: `baseline --out DIR`, `select --baseline DIR` (the change is then the
  diff between the recording's commit and the working tree).
* Exit codes: 0 = `status: ok`; 1 = `status: error` (JSON still printed; the caller runs
  everything); 2 = usage error. Large JSON answers are flushed completely through pipes.
* `--no-seconds` drops the only field that varies between identical calls.

## Configuration (JSON, every key optional; usually 1–3 lines)

```json
{ "vitest_args": ["--project", "unit*"], "env": {"CI": "1"} }
```

| key | meaning |
|---|---|
| `vitest_bin` | Vitest executable, relative to the run directory or the repository root (default `node_modules/.bin/vitest`) |
| `cwd` | directory, relative to the repository root, that the project's test command runs in (default `.`; set it when the Vitest config lives in a sub-package of a pnpm/yarn/npm workspace) |
| `vitest_args` | arguments of the project's normal full-suite run: `--project` filters, `--root`/`--dir`, positional file filters, `--no-isolate`, `--pool`, `--maxWorkers=N` (allowed and recommended: use the worker count of your CI so durations match). Do not put coverage or reporter options here |
| `env` | extra environment variables for the baseline run (and for the re-transform check) |
| `baseline_timeout_s` | kill the baseline run after this many seconds (default 21600 = 6 h; plan for 2.5x your plain suite). The `tia` front end has its own limit, `tia baseline --timeout` (default also 6 h) |
| `baseline_timeout_factor` | multiply every project's `testTimeout` and `hookTimeout` during the baseline run only (default 3; 1 = unchanged). Instrumented code is slower; a longer timeout can only let a test run further and record more, never less. Timeouts written in the test code (`it(name, fn, 60000)`, `{ timeout }`) are not scaled |
| `ignore` | extra globs of documentation-like files (selected only when a test read them) |
| `run_all` | extra globs of configuration-like files (a change runs everything) |

Without a config file the defaults are used (plain `vitest run` at the repository root). Typical
shapes: workspace with a root `vitest.config` and `test.projects` → nothing or a `--project`
filter; one package of a monorepo → `"cwd": "packages/x"` or `"vitest_args": ["--root", "packages/x"]`.
Not supported: a full suite made of several separate Vitest invocations (record one of them, or
use a root config with `projects`), browser mode, Yarn PnP without `node_modules`.

### Configuring a large project (checklist)

1. Find the command your CI uses for the full suite, e.g. `pnpm exec vitest run --project='!e2e'
   --maxWorkers=4`. Everything after `vitest run` goes into `vitest_args`, one array element per
   argument (`["--project", "!e2e", "--maxWorkers=4"]`). If the command runs in a sub-package, set `cwd`.
2. Run the plain suite once and note its time T and the test files that fail at the base commit.
3. Set `baseline_timeout_s` above 2.5 x T if T is longer than about 2 hours (the default allows 6 h).
4. Build the baseline at a clean commit (`tia baseline --store DIR --config FILE`) and read the
   `WARNING` lines it prints (list below). They say which test files every change will select, and why.
5. Typical shapes: workspace with a root `vitest.config` and `test.projects` -> nothing or a `--project`
   filter; one package of a monorepo -> `"cwd": "packages/x"`.

### Warnings printed by `baseline` (stderr; also `console_warnings` in `meta.json`)

* test files that **failed during the baseline run** (count, failed tests, timeouts): their recording
  stops at the failure, so `select` adds them for every effective change (`baseline-failed`). If they
  pass in the plain run, the instrumentation made them slower: raise `baseline_timeout_factor` (timeouts
  written in test code are not scaled; timing-ratio assertions cannot be helped) and rebuild. The exit
  code of `baseline` stays 0: the recording is usable, only wider.
* Vitest exit code not 0 without a failing test file (unhandled errors, source type errors);
* test files that reported no coverage (`uncovered` for every change);
* programs started by the main process (globalSetup, plugins): every change selects everything
  (`global-subprocess`). Vitest's own pool workers, the esbuild service, `git` and Vitest's type checker
  (`tsc`/`vue-tsc` started for type-check projects) are not counted;
* projects without isolation (`non-isolated`), test files that start subprocesses (`subprocess`), modules
  without a usable source map, type-check projects whose program could not be rebuilt, a test run that
  changed the tree.

## Output (`select --json`)

```json
{"schema_version": 2, "engine": "vitest", "status": "ok",
 "base": {"commit": "<sha of the recording>", "ref": "origin/main"},
 "granularity": "files", "run_all": false, "run_all_reasons": [],
 "selected": ["src/a.test.ts"],
 "groups": [{"reason": "evidence", "rule": "executed-unit", "path": "src/x.ts", "unit": "parse",
             "detail": "...", "tests": ["src/a.test.ts"]}],
 "time": {"selected_s": 1.2, "total_s": 40.1, "share": 0.03},
 "changed": [{"path": "src/x.ts", "class": "source"}],
 "precise": ["src/a.test.ts"], "safety": [], "safety_reasons": [], "load_level": [], "seconds": 0.6}
```

* `selected = precise ∪ safety` (repo-relative test file paths; a file that runs in several Vitest
  projects is listed once and runs in all of them). With `run_all` every test file is selected
  and `run_all_reasons` lists `{path, rule, detail}` per rule that forced it.
* `time`: per-file durations recorded at baseline (collect + setup + run, summed over the
  projects a file runs in). Files without a recorded duration (new test files, crashed files)
  count as the mean recorded duration; a recording without any duration counts 1 s per file.
  Always present when `status` is `ok`.
* `changed[].class`: `source`, `test`, `noop`, `config`, `noncode`, `ignored`.

### Group rules

Evidence on **data** — the test file read, owns or imported this changed non-code file. A model
must never drop these tests:

| rule | meaning |
|---|---|
| `data-read` | the test file read, listed or checked this path through `fs` (or Node's `require`) at baseline (fixtures, snapshots, tsconfig read by a test, ...) |
| `snapshot-owner` | `__snapshots__/<name>.snap` belongs to test file `<name>` (Vitest's default location) |
| `data-module` | a non-code file (JSON, CSS, ...) imported as a module by the test file |

Evidence on **code** — the recording shows the test file executed or loaded the changed code:

| rule | meaning |
|---|---|
| `executed-unit` | the changed function/method/class-field body was executed by the test file (`unit` names it) |
| `name-level` | changed side-effect-free top-level declarations, followed through references and imports to the test files that use the names |
| `loaded` | other load-time code changed: every test file that loaded the module |
| `deleted-loaded` | deleted module: every test file that loaded it |
| `stale-baseline` | the file differs from the recorded version: every test file that loaded it |
| `test-file` | the changed (or new) test file itself |
| `test-importer` | test files that import the changed test file |

Safety net (`reason: "safety"`):

| rule | meaning |
|---|---|
| `uncovered` | changed code no test executed / module no test loaded / deleted unloaded file: Vitest's import graph; also test files that reported no coverage |
| `load-level` | change could not be parsed: import graph |
| `new-file` | new file reachable through a recorded directory listing, existence check or `import.meta.glob` |
| `mock-file` | new file in a `__mocks__` directory: test files that use `vi.mock` and loaders of the mocked module |
| `non-isolated` | project runs without isolation (`isolate: false`, or test files shared a worker at baseline): every test file of the project |
| `subprocess` | test files that spawned subprocesses / worker threads at baseline (their coverage is incomplete) |
| `shared-file` | test files that read a path another selected test file writes (data passed between test files through the disk). A plain directory listing or check of a directory counts only if the writer can have changed that directory's own entries: a write deep below an entry that is a directory holding git-tracked files does not (it exists before the run whatever the writer does); a recursive listing (`recursive: true`, `fs.glob`) and the source of a copy (`fs.cp`) count for any depth |
| `generated-input` | test files that loaded/read files generated during the run outside the workers |
| `global-subprocess` | the main process (globalSetup, plugins) started programs during the run: every test file (Vitest's type checker run with `--noEmit` is not counted; `typecheck.build` is, because `tsc --build` writes output that test files may load) |
| `baseline-failed` | test files that failed or timed out during the baseline run (their recording stops at the failure): added for every effective change |
| `typecheck-closure` | type-check test files whose program closure (imports, references, transitively) contains the changed file |
| `typecheck-program` | every type-check test file of the project: the changed file is in the checked program but imported by no type-check test file (its type errors are "source errors" that fail the run), declares globals (script file, `declare global`, `declare module`, or a module that lost its last import/export), is a new TypeScript/JavaScript/JSON file anywhere in the repository (it can join the program through `include` or take over an import that existed before), or is a tsconfig file |
| `typecheck-derived` | type-check test files whose program closure holds files inside the repository that git does not track (build output, e.g. a workspace package's `dist/*.d.ts` reached through its `package.json` `types`), for a change of any tracked TypeScript/JavaScript/JSON file that is not a test file: a build step would regenerate that output from tracked sources, and which sources is not recorded |
| `typecheck-unknown` | every type-check test file of the project for any change of a TypeScript/JavaScript/JSON/tsconfig file: the program could not be rebuilt (checker other than `tsc`, `typecheck.build`, the project's own TypeScript not loadable, `preserveSymlinks`, more than 400 type-check files, parse error, recording of an older engine) |
| `tsconfig-emit` | a TypeScript/JS project configuration change makes Vite emit different code (or resolve imports differently) for these modules: test files that loaded them |
| `tsconfig-dynamic-import` | with such a change, when it touches an option that can change module resolution (anything other than known emit/type-checking options, or a top-level key such as `extends`/`include`): test files that loaded modules with computed dynamic imports (resolved at run time, outside the transform) |

`run_all` rules: `no-baseline`, `environment` (installed dependencies / Node differ),
`global-config` (manifest, lockfile, Vite/Vitest config and its imports, globalSetup and its
imports, `.env`, `forceRerunTriggers`), `tsconfig-unverified` (the re-transform check could not run), `main-process-read`
(a file read by the main process during the run — plugin, globalSetup — and loaded by no test),
`unknown-file` (non-code file nobody read, documentation-like file named in a config file),
`new-file` (new non-code file nobody references), `browser-mode` (a project runs in browser
mode: no evidence can be recorded).

## What the baseline records

For every test file (and every Vitest project it runs in), from inside the worker:

* V8 precise coverage taken after each test file, mapped back to the original source through
  the source map of the transform Vitest executed; granularity: *evidence units* — the module's
  load-time code (unit 0) and every function/method/accessor/arrow body and non-static class
  field initialiser;
* files read / checked and directories listed through `fs` and files loaded by Node's own
  `require` (inside the repository; outside it only to match writes), files written / created /
  renamed / deleted (anywhere), subprocesses and worker threads started, the worker's
  process/thread id;
* per-file duration.

From the main process: the files it read and the subprocesses it started after the coverage
provider was initialised (plugins, globalSetup, transforms); Vitest's import graph per test file
(the walk `vitest --changed` does); the hash of every module transform (code + resolved imports);
the resolved configuration (projects, include/exclude/includeSource, setup files, globalSetup and
its imports, config-file dependencies, pool, isolation, environment, typecheck,
`forceRerunTriggers`); a fingerprint of installed dependencies and Node.js. Derived: writer →
reader edges between test files, files generated during the run, test files using `vi.mock`,
modules with computed dynamic imports, modules using `import.meta.glob`.

Rebuild the baseline whenever the base commit changes (one per commit in the store); `select`
detects a dependency/Node difference and then runs everything.

## Selection rules (summary)

| changed thing | selected |
|---|---|
| file read through `fs` by a test at baseline | those test files, always (`data-read`) |
| JS/TS module whose transpiled output is identical (types, comments, formatting) | nothing (`noop`) |
| function body / class field initialiser executed by test files | those test files |
| side-effect-free top-level declarations | users of the changed names (name-level), else every test file that loaded the module |
| other load-time code | every test file that loaded the module |
| code no test executed, module no test loaded | Vitest import graph (safety) |
| test file | itself + test files importing it |
| `__snapshots__/X.snap` | test file X |
| non-code module | test files that loaded it |
| `tsconfig*.json` / `jsconfig*.json` | readers + test files loading modules whose Vite transform changes (re-transform check with the project's own Vite and plugins) + every type-check test file; `run_all` if the check cannot run |
| any change, also a type-only one (type-check projects) | type-check test files whose program closure contains it; every type-check test file of the project for global declarations, files in the program no type-check file imports, new files, tsconfig files. A type-only change selects no runtime test file through the code it touches, but in a project with type-check test files it still switches on the global safety rules (`subprocess`, `uncovered`, `baseline-failed`, `generated-input`) |
| manifest, lockfile, Vite/Vitest config and imports, globalSetup and imports, `.env`, `forceRerunTriggers`, installed deps | everything |
| file read by the main process (plugin) and by no test | everything |
| documentation / CI / editor / linter file nobody read, not read by the main process, not named in a config file | nothing (`ignored`) |
| other non-code file nobody read | everything |
| new file | itself if a test file (include, or includeSource with an in-source block); else listings, existence checks, `import.meta.glob`, `__mocks__`; new unreferenced non-code file ⇒ everything |
| every effective change | plus: whole project if not isolated; subprocess spawners; files without coverage; files that failed during the baseline; users of generated files; everything if the main process spawned a program; readers of files written by selected tests |

## Self-test

```bash
cd tia/vitest/test/deps-v4 && npm ci --legacy-peer-deps && cd ../deps-v5 && npm ci --legacy-peer-deps && cd ../..
npm run selftest                       # Vitest 4 and 5; or: node test/run-selftest.mjs v5 --suite toy2
```

Suites: `toy` (one case per Phase 1 rule), `toy-noisolate` (`--no-isolate` on the command line),
`toy2` (multi-project workspace: shared disk cache between test files, globalSetup imports,
setupFiles imports, `__mocks__`, in-source tests, `import.meta.glob`, computed dynamic import,
native `require` of JSON, `isolate: false` project, `vmThreads` pool, `happy-dom`, plugin reading a
data file in the main process, docs file, tsconfig changes that do / do not change emitted code,
code run in a child process), `toy3` (globalSetup that generates files in a subprocess), `store`
(commit-keyed store, `--base`, `no-baseline`, unknown ref, >64 KiB JSON through a pipe). Every
case also checks the contract fields and that two calls give identical output.

## Limits

* Evidence is per test file, not per test case: a hub function selects every file that calls it.
* Code run outside the test workers is not covered by coverage: config, plugins, globalSetup and
  their imports run everything; files the main process reads run everything; subprocesses
  started by tests add those test files for every change; subprocesses started by the main
  process add every test file for every change.
* Data passed between test files through the disk is followed (writer → reader); data passed
  through a server started in globalSetup, through the network or through environment
  variables of a shared process is not.
* A change to a module reachable only through a computed dynamic import that no test executed is
  selected through Vite's import graph only.
* Browser mode is not supported (coverage is collected with `node:inspector`): `select` returns
  `run_all` with rule `browser-mode` for any change.
* Type-check test files: see below. Runtime test files are never selected because type checking ran.

## Type-check test files (`typecheck.enabled`)

Vitest runs the checker (`tsc --noEmit -p <typecheck.tsconfig>`) in the main process, over the whole
program of that tsconfig, and maps the errors found in a type-check test file to it; errors in other
files of the program are "source errors" that fail the run. What decides the result of a type-check
test file T is the type of everything T imports or references (transitively), the global declarations
of the program, the compiler options and the installed packages. At baseline the engine rebuilds,
with TypeScript's own program construction (the project's own TypeScript), the program of
every type-check project and the program of each type-check test file alone (its closure), and
records the files of each. `select` then: closure member -> those test files; in the program but in no
closure, or global declarations, or a new file, or a tsconfig file -> all
type-check test files of the project; otherwise none. Type-only changes (identical JavaScript) are
no-ops for the runtime test files that load the changed module but are handled by these rules; they
also keep the global safety rules on (a test file may run a type checker or a build in a child
process). The checker process (`tsc --noEmit`) is therefore not treated as "the main process started
a program"; in build mode (`typecheck.build`) it is, because it writes output. Installed packages (`@types`) are covered by the
environment fingerprint (`run_all`).

Build output in the program: in a monorepo the checked program often reaches other workspace
packages through their `package.json` `types`, i.e. through generated `dist/*.d.ts` files that git does
not track. Without a build these files do not change with the sources, but a pipeline that builds
before testing regenerates them, and a source change outside the program can then change the result
of a type-check test file. Which sources produce which output is not recorded (often the same package,
but code generators cross packages), so the type-check test files whose closure holds such a file are
selected by every change of a tracked TypeScript/JavaScript/JSON file that is not a test file
(`typecheck-derived`). This costs only type-check test files; runtime test files are not
affected. Generators reading other inputs (YAML, GraphQL, ...) are not covered.

When the program cannot be rebuilt (a checker other than `tsc`, `typecheck.build`, the project's own
TypeScript cannot be loaded from the project root, `preserveSymlinks`, more than 400 type-check files,
a tsconfig parse error, or a recording made by an older engine), every change of a
type-relevant file selects all type-check test files of the project (`typecheck-unknown`).

## Projects without isolation (`isolate: false`)

Without isolation, the test files of a worker share one module registry and one global scope, in an
order Vitest decides at run time. What the recording can attribute per test file is still exact for
function bodies (coverage counters are reset after every test file), but not for module load-time
code (it runs only in the first test file that imports the module in that worker) and not for state:
a test file can leave module state, globals, fake timers or mocks behind that a later test file of the
same worker observes, and which test files share a worker changes from run to run. No recorded fact
bounds which test files can observe the effect of a change, so a change that reaches any test file of
such a project (evidence or safety net; also a changed test file of that project) selects every runtime
test file of the project (`non-isolated`). Type-check test files and vm pools (`vmThreads`, `vmForks`:
a fresh module graph per file) are exempt. If a large project is slow to select because of this, the
remedy is in the project: isolated test files (`isolate: true`) give per-file selections.
