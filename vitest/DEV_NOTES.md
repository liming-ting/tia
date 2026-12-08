# tia-vitest: development notes

> These are working notes from the development of the engine, kept because the code and the README refer to
> them. "Phase 0" to "Phase 3" are the rounds of the evaluation summarised in `../RESULTS.md`. Paths such as
> `harness/...`, `bench.../`, `results/...` and `$WORK/...` belong to the evaluation, which is not part of this
> repository, so the commands that use them cannot be run from here. The numbers in this file come from
> development sets, not from the blind tests.

Phase 1 notes are condensed at the end. This file covers the Phase 2 hardening. The
development set is:

- Phase 0 changes (`bench/`): vuejs/core 40, honojs/hono 39;
- Phase 1 changes (`bench_p1/`): vuejs/core 33, honojs/hono 30, reduxjs/redux-toolkit 34.

Scored with `harness/p2_ts_score.py`. "Before" is the Phase 1 engine's records; "after" is the
current code, with baselines A, A and B rebuilt for every project.

## Phase 3 shakedown (engine 0.2.0)

The frozen engine (0.1.0) was set up on two large projects it had never seen: ts-s1 =
typescript-eslint (327 test files, 15 Vitest projects, 14 of them `isolate: false`, 3 type-check
projects with 6 `*.test-d.ts` files) and ts-s2 = mermaid (2,030 test files, 6 projects). One round of
changes was allowed, using these two projects only; the result is measured later on a project not
seen here, so every change below is a general rule, argued from the mechanism, never keyed to a
layout of the two projects.

### B. Type-check test files

What the engine saw: Vitest runs the checker in the main process (`tsc --pretty false --noEmit
--incremental --tsBuildInfoFile ... [-p <typecheck.tsconfig>]`, from Vitest's `Typechecker.spawn`),
over the whole program of that tsconfig. The main-process recorder logged it as a spawn, and
`global-subprocess` added all 327 test files to every change. The 6 type-check files never run in a
worker, so they were also in `no_coverage` (`uncovered` for every change). And any project with
`typecheck` switched off the no-op proof for every file, turned tsconfig and `.d.ts` changes into
run_all.

Changes:
* The recorder now records per test file whether it ran in type-check mode (`File.meta.typecheck`,
  Vitest 4 and 5) and the resolved `typecheck` options of every project (checker, tsconfig, build,
  allowJs, include/exclude).
* At baseline (`lib/typecheck.mjs`), for each type-check project with the `tsc` checker, the program
  of its tsconfig is rebuilt with TypeScript's own `createProgram` (the project's TypeScript if it
  can be required from the project root, else the engine's), plus the program of every type-check
  test file alone (= its closure). Recorded: the in-repo files of the program, closure membership
  per file, the files with global declarations (script files, `declare global`, `declare module`),
  the tsconfig files (extends chain, references) and the directories new files enter through
  `include` (`wildcardDirectories`).
* `select`: a changed file in the closure of T selects T (`typecheck-closure`); a file that is in the
  program but in no closure, declares globals (old or new text), is a new file in an included
  directory, a new declaration file, or a tsconfig file selects every type-check test file of the
  project (`typecheck-program`). This runs for every changed file, including runtime no-ops.
* Fallback (`typecheck-unknown`): checker other than `tsc` (vue-tsc, custom), `typecheck.build`,
  more than 400 type-check files, tsconfig parse error, a test file outside the rebuilt program,
  5 minute limit, or a recording of an older engine: every change of a TS/JS/JSON/tsconfig file
  selects all type-check test files of the project.
* The checker spawn (`tsc`/`vue-tsc` with Vitest's argument patterns: options first, with `--pretty false` and `--noEmit` or `--build`; 4.x puts `--noEmit` first, 5.x `--pretty false`; and
  only if some recorded project uses that checker) no longer counts for `global-subprocess`.
  Argument: the checker runs no project code; it only reads files, and its output decides only the
  type-check test files, which have their own rule. Any other checker command keeps the wide rule.
* The no-op proof (identical esbuild output) is valid again for runtime test files in projects with
  type checking; type-check test files themselves are never no-ops. tsconfig changes are no longer
  run_all with type-check projects: the re-transform check decides the runtime side, all type-check
  test files are added. `.d.ts` changes are handled by program membership.
* Type-check-only test files are no longer in `no_coverage`, and are not widened by `non-isolated`
  (they never share a worker).
* Build output in the program (`typecheck-derived`, added after the first ts-s1 ground-truth pass).
  On ts-s1 every type-check closure reaches the other packages, and even its own package, through
  `dist/*.d.ts` (project references and workspace `package.json` `types`): 526 of the 569 in-repo
  program files of the three type-check projects are not tracked by git. The planted type-only
  change in `src/.../Rule.ts` (which breaks `Rule.test-d.ts` once `dist` is rebuilt) therefore
  selected nothing. It did not fail in the plain run either (no build step), so the ground truth
  could not catch it, but a pipeline that builds before testing would. Which sources produce which
  output is not recorded and code generators cross packages (`types/dist/generated/ast-spec.d.ts`
  comes from `ast-spec`), so the rule is wide: type-check test files whose closure holds an untracked
  in-repo file are selected by every change of a tracked TS/JS/JSON file outside the program that is
  not a test file. Cost on ts-s1: the 6 type-check files, share +0.018 per change. The type-check
  information format is versioned (`TYPECHECK_INFO_VERSION` 2); information of version 1 falls back
  to `typecheck-unknown`. Self-test: toy4 `lib/dist/greet.d.ts` (ignored) built from `lib/src/greet.ts`.

Safety argument (narrowed rule): a type-check test file's result is the set of errors tsc reports in
it; that depends only on its own text, the declarations it reaches through imports/references
(transitively), global declarations of the program, compiler options and installed type packages.
Closure membership covers the second, global-declaration detection on old and new text the third,
tsconfig files the fourth, the environment fingerprint the fifth (run_all). Source errors (in files
of the program that no type-check file imports) are covered by selecting all type-check files of
the project, because then tsc runs and reports them. When the argument does not hold (programs not
rebuilt as tsc would: other checker, build mode, project references resolved differently by a
different TypeScript version are mitigated by using the project's TypeScript), the fallback is all
type-check files. Self-tests: toy4 (12 cases), including the fallback and an old recording.

### C. Failures during the baseline

What the engine recorded: the per-file coverage up to each failure, the failed files only in
`meta.json`, nothing on the console, exit 0. A failed or timed-out test stops early: code it would
have run in a passing run (for example in the plain run, where it is faster) has no evidence, so a
later change to that code could be missed. That was a real miss risk on ts-s2 (26 files).

Changes:
* Recorded: failed runtime test files (`failed_runtime_tests`), counts of failed tests and timeouts.
* Rule `baseline-failed`: those files are added for every effective change (like files without
  coverage). Type-check failures do not shorten any recording and are only reported.
* Console warning after the baseline (stderr of the engine, forwarded by `tia baseline`), with
  counts, the meta.json and vitest.log paths and the remedy; also stored as `console_warnings`.
* `baseline_timeout_factor` (default 3): every project's `testTimeout` and `hookTimeout` are
  multiplied during the baseline run only (set on the resolved project configs when the coverage
  provider is initialised, before any worker starts; Vitest serialises the config per run). A longer
  timeout can only let a test run further, so the recording can only grow. Per-test timeouts written
  in test code and timing-ratio assertions are not affected; those files stay `baseline-failed`.

### D. `isolate: false`

What can be attributed: function bodies exactly (V8 counters are reset by `takePreciseCoverage`
after every test file); module load-time code only to the first test file that evaluated the module
in that worker (later files in the same worker also lose the coverage of that module entirely,
because the engine requires the module's top-level function to have run); state not at all. Which
files share a worker is decided at run time and differs between runs. A test file can leave module
state, globals, fake timers or mocks behind that a later file observes, through modules it never
imports itself. No recorded fact bounds which test files can observe a change, so the rule stays
"every runtime test file of the project", now excluding type-check-only files. Documented in the
README ("Projects without isolation").

### E. Wide groups on ts-s2

`shared-file`: the writer (`packages/bench/src/dr-counter.spec.ts`) is selected for every change by
`subprocess` (it runs DynamoRIO in a child process), and 357 readers only listed `packages/`
(non-recursively; the write was `packages/bench/dist/site/instructions/batch-manifest.json`). A plain
listing (or a stat/exists/realpath) of a directory depends only on that directory's own entries; an
entry that is a directory holding git-tracked files exists before the run whatever a test writes
below it, and deleting it would be recorded as a write of that entry itself. So an edge from a
plain listing/check of p to a write w below p is kept only when w is a direct entry of p, or the entry
of p on the path to w is not a tracked directory (or outside the repository). Recursive listings
(`recursive: true`, `fs.glob`, recorded separately now) keep every edge below. `fs.glob` was
recorded as a path containing the pattern before; it is now a recursive listing of the pattern's
static base directory (this also widens `new-file`, the safe direction).

`subprocess`: kept. The 38 spawners start node with the project's code (tsx), the esbuild service
(bundles project files), git (reads the working tree) or DynamoRIO. A child process can read any
file; nothing recorded bounds what it depends on.

### Results (engine 0.2.0, commits 24c7020, 0303238 and the documentation commit after them)

Baselines (same machine, shared, `--maxWorkers=4`, plain run times from the shakedown):

| project | plain | baseline | ratio | failed files | printed |
|---|---|---|---|---|---|
| ts-s1 | 148 s | 336 s / 265 s (two runs) | 2.27x / 1.79x | 0 | non-isolated projects (15), 9 subprocess spawners, 53 transforms without source map |
| ts-s2 | 1705 s | 3817 s | 2.24x | 8 (11 tests, 9 timeouts) | the failure warning with counts, meta.json and vitest.log paths and the remedy; 38 subprocess spawners |

ts-s2 failures went from 26 files (44 tests) to 8 with the timeout factor 3. The 8 left: two
timing-ratio assertions, six tests with timeouts written in the test (15 s to 180 s) that the
instrumented run exceeds. Both are only widened (`baseline-failed`), not fixable from outside.

Shakedown commits, before (frozen 0.1.0, shakedown store) and after (0.2.0, new store):

| ts-s1 | before | after |
|---|---|---|
| 398d3629 | run_all | run_all (unknown `nx.json`, package.json) |
| 76da8597 | 327, 1.0 | 15, 0.115 |
| c628d15a | 327, 1.0 | 213, 0.745 (non-isolated eslint-plugin) |
| 0c333094 | 327, 1.0 | 18, 0.117 |
| 73cb4fde | run_all | run_all (package.json) |

| ts-s2 | before | after |
|---|---|---|
| a1ad6a29 | run_all | run_all (environment) |
| 96264b06 | 382, 0.107 | 50, 0.280 |
| a6ab0568 | 584, 0.445 | 302, 0.449 |
| 7b6d88c4 | 745, 0.565 | 519, 0.577 |
| 1e2e07fa | 637, 0.485 | 378, 0.493 |

On ts-s2 `shared-file` fell from 233-340 files to 1 (the writer itself); the share stays because the
8 `baseline-failed` files are among the slowest of the suite. Before, those 26 files were missed
silently.

Ground truth, ts-s1 (20 full runs): 13 reversed commits (3 shakedown, 10 fresh), 6 planted changes
(type-only in a source behind `dist`, runtime change in a shared module of a non-isolated project,
module-level registry change, data file, file only a child process reads, type error in a runtime test
file that only the checker sees), 1 commit of the second fresh set: no miss. The planted type error is
an "Unhandled Source Error" with no failing file; the selection holds the project's type-check file,
so the checker runs and reports it. The planted `dist` case does not fail without a build (the plain
run does not build); it is covered by `typecheck-derived`, added after this run.

Ground truth, ts-s2: 96264b06 and 1e2e07fa with full runs. 96264b06: the one failing file was
selected. 1e2e07fa: `language-service/src/front-matter.spec.ts` failed and was not selected. Its test
"over the corpus front matter" takes 3.7 s of a 5 s timeout in a full run and took 5.26 s in this one;
the recording shows it neither loads nor reads any changed file (its loads are in `core`, the change is
in `mermaid/src/generated` and `tools/gen-config`); run alone with the change three times it passes
(2.9 to 3.0 s). A load-dependent timeout, the kind the shakedown already reported for the plain run,
not a miss of the change. Targeted checks: a file only a child process runs
(`public-gate-cli.ts`, changed exit code) selected its spawner, which fails alone with the change and
passes without; running the manifest writer alone leaves the listing of `packages/` unchanged.

Fresh ts-s1 commits: the tool changed (`typecheck-derived`, Vitest 4 checker arguments) after the
first ten were selected, so ten more further back were taken after the last change. All selections
identical over 3 runs, select 0.2 to 0.4 s (8.5 s with a tsconfig change in a fixture).

Dev set (snapshot of 0303238): 176 change records, 173 identical to the r2 reference; the other 3
(`real-55dad62`, `real-64accc7`, `real-c7ff08f`) are harness errors (their change templates are
missing in this environment), scored as run_all. Without them every mean is unchanged (vue P0 0.800,
hono P0 0.921, P1 identical), 0 misses, identical selections over 3 runs.

Self-test: all suites on Vitest 4 and 5 (146 checks), toy4 with 15 cases per version.

### Weak spots

* `isolate: false` projects stay whole-project (213 of 327 files for most ts-s1 changes).
* `typecheck-derived` is wide on purpose; a mapping from `dist` declarations to sources through
  project references could narrow it. Generators reading non-TS inputs (YAML, GraphQL) are not
  covered, and runtime test files that load untracked build output are not covered either (they
  are treated like installed packages).
* tsconfig files anywhere (fixtures included) select all type-check files (cheap, kept).
* `baseline-failed` files are often the slowest of the suite; timeouts written in test code are not
  scaled.
* ts-s2: 38 `subprocess` spawners on every change (DynamoRIO, tsx children, git, pnpm pack).
* Restart at 09:06: the ts-s1 baseline, the ts-s2 baseline (not counted against the budget) and the
  dev run were killed and repeated; the queued full self-test and dev run were also requeued after
  `typecheck-derived` and again under the new queue wrapper.

## Projects seen during development

- Development set: vuejs/core, honojs/hono, reduxjs/redux-toolkit.
- Smoke tests (out-of-the-box check, not scored): **pmndrs/zustand**, **unjs/unhead**.

## Results: before / after

| set / project | changes | misses (before → after) | run_all | skip, failing changes: mean / median | skip, green changes: mean / median | identical in 3 runs (A, A, B) | baseline A / B s | select s, median (max) |
|---|---|---|---|---|---|---|---|---|
| P0 vue | 40 | 0 → 0 | 1 → 1 | 0.787 / 0.883 → 0.787 / 0.883 | – | 40/40 → 40/40 | 37.5 / 39.0 → 82.7 / 99.8 | 0.58 → 0.88 (1.3) |
| P0 hono | 39 | 0 → 0 | 0 → 0 | 0.923 / 0.976 → 0.923 / 0.976 | – | 39/39 → 39/39 | 20.9 / 22.0 → 70.9 / 68.8 | 0.55 → 0.91 (1.4) |
| P1 vue | 33 | 0 → 0 (partial-file c09 both) | 1 → 0 | 0.710 / 0.835 → 0.710 / 0.835 | 0.897 / 0.986 → 0.897 / 0.986 | 33/33 → 33/33 | 40.7 / 39.7 → 82.7 / 99.8 | 0.55 → 0.91 (8.5) |
| P1 hono | 30 | 0 → 0 | 0 → 0 | 0.851 / 0.965 → 0.851 / 0.965 | 0.918 / 0.986 → 0.918 / 0.986 | 30/30 → 30/30 | 25.9 / 23.8 → 70.9 / 68.8 | 0.65 → 0.97 (1.6) |
| P1 redux | 34 | 0 → 0 | 4 → 1 | 0.338 / 0.238 → 0.411 / 0.275 | 0.866 / 0.938 → 0.866 / 0.938 | 34/34 → 34/34 | 36.7 / 37.8 → 64.2 / 83.1 | 0.58 → 1.03 (4.8) |

The "after" timings were measured while up to three heavy jobs shared four cores (the developer
CPU lane, from 2026-12-06), so the seconds are not comparable with "before". The selections
are. A clean timing would need a quiet machine. On the earlier, quieter r1 run the baselines
took 46 / 45 s (vue), 33 / 30 s (hono) and 49 / 47 s (redux), and select took 0.6–0.7 s.

Changes from before to after, per change:
- P1 vue c11 (`useDefineForClassFields`): run_all → 183/185 files through one `tsconfig-emit`
  group. The option changes the emitted class fields of almost every module, so "everything"
  is the real effect.
- P1 redux c10 (`jsx` in `tsconfig.test.json`): run_all → 34/81 files (skip 0.11).
- P1 redux c21 (`strict`): run_all → 1 file (skip 0.94). The only effect is the test that reads
  the tsconfig (`data-read`); no module's transform changes.
- P1 redux c32 (`paths`): run_all → 2 files (skip 0.94).
- No other selection changed.

Notes:
- "Skip" is skipped test time divided by suite time. It is reported separately for changes
  where tests fail and for changes where everything stays green.
- Select time includes the re-transform check. That check runs only for tsconfig/jsconfig
  changes and costs 3–8 s; every other change takes about 0.5–1 s.

## Item 1: evidence attributed to the wrong test file

How evidence is attributed: V8 coverage is taken after every test file in the worker (the
coverage provider's `takeCoverage` hook). fs, `require` and `child_process` activity is recorded
per test file by patching inside the worker, and is reset after each file. The worker's pid and
thread id are recorded with every file. Evidence can therefore be mis-attributed only when state
outlives a test file. The table lists every route checked.

| Route | Status | Mechanism |
|---|---|---|
| `isolate: false` in a project config, in `poolOptions`, or via `--no-isolate` | covered | The resolved per-project `isolate` and pool are recorded. Workers that ran more than one test file are also detected from the recorded pid:thread. Either way, a code change in such a project adds **every test file of the project** (`non-isolated`), because module state from one file can affect another. vm pools (`vmThreads`/`vmForks`) are excluded: their resolved `isolate` is false, but they re-evaluate every module per file (checked on Vitest 4.1 and 5.0). Self-tests: `toy-noisolate` and toy2 `shared` / `vm`. |
| globalSetup | covered | Runs in the main process, so coverage cannot see it. Its import closure is added to the run_all config files (`global-config`). Main-process fs reads are recorded from the provider's start, which is before globbing and globalSetup. A changed file that only the main process read and no test loaded → run_all (`main-process-read`). Main-process subprocesses → `global-subprocess`. Files generated during the run outside the workers → `generated-input`. Self-tests: toy2 `global-helper`, toy3. |
| setupFiles | covered | Run inside the worker before each test file, so their coverage belongs to that file. Self-test: toy2 `each-helper`. |
| Worker caches (in-memory) | covered | With isolation, each file gets a fresh module graph. Without it, see the first row. |
| Disk caches / data passed between test files | covered | Writes are recorded per test file. At select time a fixpoint adds every test file that reads, lists or checks a path written by an already-selected test file (`shared-file`). Self-test: toy2 cache writer and reader through `os.tmpdir()`. |
| `vi.mock` with a factory, `vi.doMock`, `importOriginal` | covered | The factory runs in the test file, so its coverage is attributed there. A mocked module that is never loaded cannot affect the test. `importOriginal` disables name-level tightening, so the change falls back to `loaded`. |
| automock (`vi.mock(path)` without factory), `__mocks__` | covered | Automock loads the real module, so `loaded` evidence applies. An existing `__mocks__` file is ordinary loaded code. A **new** `__mocks__` file selects every test file that uses `vi.mock` plus the loaders of the sibling module (`mock-file`). Self-test: toy2. |
| `import.meta.glob` | covered | Patterns of loaded modules are recorded. A new file matching a pattern selects the loaders of that module (`new-file`). Existing matched files are covered by ordinary loaded evidence. Self-test: toy2 registry. |
| Computed dynamic `import()` | partly | Vite turns `import(\`./x/${a}.ts\`)` into a glob, so it is covered as above. Modules loaded at baseline carry ordinary evidence. A **new** module reachable only through a fully computed specifier, with no other change, a directory listing, or an existence check, is not found. Such modules are also the reason for `tsconfig-dynamic-import`. Self-test: toy2 i18n. |
| In-source tests (`includeSource`) | covered | The file is both test and source. A new file counts as a test only if it contains `import.meta.vitest`. Self-test: toy2 `iso/src`. |
| Workspace / `projects` | covered | Test keys are made relative to each project's root, and every project's resolved config is recorded. Exercised on hono (several projects), toy2 (four projects) and unhead (smoke). |
| fs reads at run time | covered | `readFile*`, `stat`/`exists`/`access`, `readdir`, `opendir`, streams, `fs.promises`, and `open` are patched in the workers and re-exported to ESM (`syncBuiltinESMExports`). Native CommonJS `require` of JSON or JS is seen through `Module._resolveFilename`. Paths inside `node_modules/<pkg>` and system directories are ignored. Dot-directories such as `node_modules/.cache` are kept. |
| Child processes / worker threads from a test file | covered (wide) | Spawners are recorded. Their child processes are not instrumented, so these files are added for every effective change (`subprocess`). Self-test: toy2 `spawn.test`. |
| Child processes from the main process | covered (wide) | `global-subprocess` adds every test file for every effective change. Vitest's own pool workers, the esbuild service and `git` are excluded, by the path of the executable/script. |
| Native addons, network, databases, env vars set by other files | not covered | Nothing records them. State shared through a server or database between test files is invisible, unless the project runs without isolation (then `non-isolated` applies). |
| Browser mode | not supported | `select` returns run_all with the reason `browser-mode` for any change (self-test `store`). |

## Item 2: wide selections on the development set, and decisions

Before (Phase 1 engine), the only selections above half the suite through the safety net were
run_all cases:

| Rule (before) | Changes | Decision | Mechanism argument |
|---|---|---|---|
| global-config: `vitest.config.ts` | P0 vue fixinv-0350e1d | kept run_all | The config decides which files run, the transforms and the environment. Its effect is not observable per test. |
| tsconfig → run_all | P1 vue c11 (`useDefineForClassFields`), redux c10 (`jsx`), c21 (`strict`), c32 (`paths`) | narrowed: `tsconfig-emit` | A tsconfig/jsconfig affects a test only (a) through what Vite's transform pipeline (esbuild/oxc and the project's plugins) emits or resolves for the modules it loads, or (b) through a test reading the file (`data-read`). (a) is checked directly. A child process loads the project's own Vitest/Vite (`createVitest`, no test run) with the **changed** tsconfig and re-transforms every module loaded at baseline, per project and environment. It compares a hash of normalised code plus resolved deps with the hash recorded at baseline. Only test files that loaded a module whose hash changed are selected. Test files that loaded modules with computed dynamic imports are added (`tsconfig-dynamic-import`), because their targets are resolved at run time. This applies only when the change touches an option that can change module resolution: any option outside a fixed list of emit/type-checking options (`target`, `strict*`, `jsx*`, `useDefineForClassFields`, ...), any top-level key (`extends`, `include`, `references`, ...), or a file that cannot be parsed. Before this narrowing, a `target` change on unhead (smoke) added 143/314 files while 0 of 1693 module transforms had changed. If the check cannot run, or any project uses `typecheck` (type errors are test results there), the result is run_all (`tsconfig-unverified` / `typecheck-config`). When every module changes (vue c11), the result is one group that lists the module count, not hundreds of groups. |
| dep: environment + `package.json` + lockfile | redux c14 | kept run_all | Installed dependencies change code no test-level evidence covers. |

New rules added in this phase could widen selections too. Each was checked on every change of
the development set:

- `global-subprocess`: on the first dev run it fired for every change on vue (c08 selected 185
  files instead of 50). The cause was Vitest's own pool workers appearing as main-process
  spawns. On pnpm, the spawn detail was truncated before `/vitest/`. Fixed: pool workers are
  matched by the package path in both node_modules layouts, and spawn details keep 1000
  characters. After the fix it fires on no development-set change.
- `main-process-read`, `generated-input`, `shared-file`, `non-isolated`, `new-file`, `mock-file`:
  fire on no development-set change (final run r2). `tsconfig-dynamic-import` appears only on
  vue c11, where everything is selected anyway.
- `tsconfig-emit` was not deterministic at first. Redux c10/c21/c32 gave different selections
  on baseline B, and on zustand every module "changed" even with no change. There were two
  causes in the transform output, neither of which changes behaviour:
  - Vitest 5.1 appends a `//# vitestCache=` comment with absolute paths;
  - Vite's SSR transform writes the bindings of named imports
    (`const a = __vite_ssr_import_0__.default["a"];const b = ...`) on one line, in the order
    the imports finished resolving.

  The hash now ignores `//# name=` comment lines and sorts such binding lines. Self-test:
  `[common] transform normalisation`. Afterwards baselines A, A and B give identical selections
  on all 34 redux changes, and a re-transform of the unchanged tree matches the baseline for
  273/273 modules (redux) and 31/31 (zustand).

Narrowed without run_all, by mechanism:

- **CI, editor, linter and release files** (`.github/`, `.circleci/`, `.gitlab-ci.yml`, travis,
  appveyor, azure, `.devcontainer/`, gitpod, `.vscode/`, `.idea/`, `.cursor/`, `.claude/`, biome,
  oxlint, dprint, cspell, typos, knip, renovate, size-limit, typedoc, `.npmignore`,
  `.dockerignore`, `vercel.json`, ...). They are documentation-like: neither Vitest nor Vite reads
  them during a run, so they select only their test readers (`data-read`). Without readers they
  select nothing.
- **Docs** (`*.md`, `LICENSE`, `docs/**`): same rule. The exception is a docs file whose basename
  appears in a Vite/Vitest config file: a plugin may read it, so it runs everything.
- **Snapshots**: `__snapshots__/X.snap` → test file X, plus readers. This applies only when no
  project has a custom `resolveSnapshotPath`; otherwise the file is treated by reads only
  (snapshots are read through fs, so `data-read` still applies).
- **Unread new non-code files** remain run_all (`new-file`): Vite plugins or the config may glob
  them.

Kept run_all: Vite/Vitest config files and everything they import, globalSetup closures,
manifests, lockfiles, `.env*`, `.npmrc`/`.nvmrc`, `forceRerunTriggers`, dependency and Node.js
fingerprint mismatches, and `tsconfig*` with `typecheck` projects.

## Item 3: CONTRACT.md

All fields and flags are implemented:

- `baseline --store DIR` writes `<store>/<HEAD sha>/baseline.json`.
- `select --store DIR [--base REF]` uses `git merge-base HEAD REF` (HEAD when `--base` is
  omitted). The change is the diff between that commit's recording and the working tree, plus
  untracked files.
- When the store has no recording for that commit, the result is run_all with reason
  `no-baseline`. Its universe and `time` come from the store's most recent recording; without
  one, 1 s per file. An unknown REF is an error (exit 1).
- `--out` / `--baseline` from Phase 1 still work.
- Output: `schema_version` 2, `base`, `groups` (`reason`, `rule`, `path`, `unit`, `detail`,
  `tests`), `run_all_reasons`, and `time` (`selected_s`, `total_s`, `share`), plus the Phase 1
  fields.
- `time` is always present when status is ok. Per-file durations are recorded at baseline:
  run + collect + setup + prepare + environment time. A file without a recorded duration counts
  as the mean of the known durations. With none at all, every file counts as 1 s.
- The JSON is written with `process.stdout.write`, and the process exits only after stdout has
  drained. Self-test: a JSON larger than 64 KiB through a pipe.
- Exit codes: 0 ok, 1 error (JSON with `status: "error"`), 2 usage.

Contract gaps / interpretation:

- `select --config` is accepted, but the configuration recorded with the baseline is used. A
  different runtime config would make the baseline invalid.
- No `explain` sub-command: `groups[].detail` carries the explanation for the front end.

## Item 4: robustness

- Refuses with a clear error: Node < 20, Vitest < 3 (Vitest 3 is tolerated with a warning: one
  development-set change runs on Vitest 3.1), a baseline run that fails to start, no test
  files found.
- Degrades to run_all with a reason: browser-mode projects, an environment/dependency
  fingerprint mismatch, a tsconfig change when the re-transform check fails, unknown
  configuration files, and a missing recording (`no-baseline`).
- Test files whose coverage is missing at baseline (crashed worker, browser) are added for every
  effective change (`uncovered`), never dropped.
- Setup for a new project is usually zero or one config line. The baseline is
  `tia-vitest baseline --arena REPO --store DIR`. A config file is needed only for a sub-package
  run directory (`cwd`), extra Vitest args, or env vars (README, "Configuration").
- Smoke tests on two unseen projects (`harness/p2_ts_smoke.py`): setup was zero to one config line (`{"env": {"CI": "1"}}`), and no
  project-specific rule was added.
  - **pmndrs/zustand** (Vitest 5.1, 14 test files, jsdom). 9 planted changes, 0 misses,
    0 run_all:
    - a hub edit selects 13/14 files, a leaf edit 2/14, a persist edit 6/14, a React edit 4/14;
    - tsconfig `jsx` → 5/14 (`tsconfig-emit`); tsconfig `strict` → 0/14;
    - README and CI workflow → 0;
    - test-file edit → 1.

    This project exposed the Vitest 5.1 `//# vitestCache=` comment. Before the fix, every
    tsconfig change selected 14/14.
  - **unjs/unhead** (Vitest 5.1, root `projects: ['packages/*', 'test/', 'bench/']`, 314
    project/file pairs, threads pool). 21–22 test files already fail at the base commit (packages
    that need a build; dependencies were installed with `--ignore-scripts`); the smoke harness
    subtracts them. Results for 9 planted changes:
    - `hasOwn` leaf: 111 files (0 failing);
    - `hashTag` hub: 75 files (3 failing, all selected);
    - crawler: 9 files (1 failing, selected);
    - meta alias: 9 files;
    - root tsconfig `target` and a sub-package tsconfig `target`: 5 files each (0 of 1693 module
      transforms changed; only `subprocess` remains);
    - README and CI → 0;
    - `vitest.config.ts` → run_all.

    The only "missed" files were timing flakes under load, unrelated to the changes:
    - `bench/csr-perf.test.ts` hit a 5 s test timeout in a perf benchmark. It also failed in one
      of the unchanged base runs.
    - `packages/vue/test/unit/scriptHydration.test.ts` (real 10–30 ms timers) failed once, after
      a README edit, and passed in the re-run.

    This project exposed two bugs:
    - the re-transform child truncated its result above 64 KiB (the same pipe problem as the
      CLI). Fixed: it exits only after stdout drains, and an unreadable result degrades to
      `tsconfig-unverified` run_all instead of an error;
    - `tsconfig-dynamic-import` added 143 files for a `target` change. Narrowed to options that
      can change module resolution (item 2).

## Rules: mechanism for each

Data evidence (the test file read this changed non-code file):
- `data-read`: recorded fs or `require` reads, listings and existence checks in the worker
  during that test file.
- `snapshot-owner`: Vitest's default snapshot path.
- `data-module`: a non-code module (JSON, CSS, raw) imported by the test file; Vite turns it
  into code that the test loads.

Code evidence (the test file executed or loaded this changed code):
- `executed-unit`: a function, method, accessor or class-field body with a non-zero V8 counter
  in that test file. An edit inside a body only changes behaviour when that body runs.
- `name-level`: changed side-effect-free top-level declarations, followed through lexical
  references and named imports. It falls back to `loaded` whenever the name flow is not static.
- `loaded`, `deleted-loaded`, `stale-baseline`: module load-time code runs for every importer.
- `test-file`, `test-importer`: the test itself and test files that import it.

Safety (incomplete evidence):
- `uncovered`, `load-level`: Vitest's own import graph, as used by `vitest --changed`.
- `new-file`, `mock-file`: see item 1.
- `non-isolated`, `shared-file`, `subprocess`, `global-subprocess`, `generated-input`: see
  item 1.
- `tsconfig-emit`, `tsconfig-dynamic-import`: see item 2.

Run all: config files (`global-config`), `typecheck-config`, `tsconfig-unverified`,
`main-process-read`, unreferenced new non-code files, environment mismatch, `no-baseline`.

Rules considered and rejected (from Phase 1, still valid):
- Block- or line-level evidence: hoisting and closures make it unsafe.
- Relaxing "set of imported modules changed": new imports run side effects at load time.
- Trusting coverage of subprocess spawners: their child processes are not instrumented.
- Ignoring all unread non-code files: plugins can glob them.
- A tsconfig rule by option name (for example "`strict` cannot change emit"): rejected. Whether
  an option changes emit depends on the transformer and its version (for example
  `useDefineForClassFields` defaults follow `target`). Re-transforming with the project's own
  pipeline measures the effect instead of guessing it.

## Weak spots

- Evidence is per test file. Hub functions select every file that calls them; this is the main
  limit on vue and redux.
- A test file that spawns a subprocess is added for every effective change. On CLI-heavy
  projects the skip ratio falls (safe, but wide). The same applies to the main process: a
  globalSetup that spawns anything turns every effective change into "everything".
- A new module reachable only through a fully computed `import()` specifier (no glob, listing
  or existence check) is not found.
- State shared through network services, databases or native addons between isolated test
  files is not seen.
- The tsconfig check trusts Vite's transform result. If a plugin's output depends on tsconfig
  only at run time (not at transform time), it is not detected. Type checking outside
  `typecheck` projects (for example `vue-tsc` in a separate script) is out of scope, because
  `select` serves Vitest only.
- Browser mode is not supported (run_all).
- Baselines must be rebuilt whenever the base commit or installed dependencies change. `select`
  falls back to run_all on a mismatch, or with `no-baseline`.

## Reproduction

```sh
cd /path/to/research-repo
# self-test (Vitest 4 and 5): all suites, including store/--base, the pipe and browser-mode cases
(cd tia/vitest && flock $WORK/cpu-dev.lock nice -n 5 timeout -k 10 1500 npm run selftest)
# development set (Phase 1 and Phase 0 changes; baselines A, A, B rebuilt per project)
harness/p2_ts_devrun.sh $WORK/p2dev/ts/r2        # takes the dev CPU lock per project
# (P0 real-* changes need per-change templates: $WORK/p2dev/ts/make_change_templates.sh;
#  CHANGE_TEMPLATES=DIR overrides the location)
python3 harness/p2_ts_score.py --p0-sel $WORK/p2dev/ts/r2/sel_p0 \
  --p1-sel $WORK/p2dev/ts/r2/sel_p1 --wide --detail
# "before" numbers: the same script without --p0-sel/--p1-sel (Phase 1 records)
python3 harness/p2_ts_score.py --wide
# smoke test on an unseen project (clean clone with dependencies installed)
flock $WORK/cpu-dev.lock nice -n 5 timeout -k 10 3600 python3 harness/p2_ts_smoke.py \
  --repo DIR --config CFG.json --changes CHANGES.json --out OUTDIR
```

## Phase 1 summary

At the end of Phase 1, on the 79 Phase 0 changes: 0 misses. Mean skip was 0.787 (vue) and
0.923 (hono), with 1 run_all (`vitest.config.ts`). The rules introduced then (evidence units,
no-op proof by transpiling, name-level tightening, fs reads, snapshots, config run_all, import
graph safety net, subprocess, uncovered, isolate false, new files, per-project roots) are
described above and in the README.

### Review before the freeze (lead, after an independent read of the diff)

An independent reviewer read `c4d0f13..d0391ad` looking only for ways a change could be missed, and
confirmed four of its findings by runs on a copy of `toy4`. Each finding was answered by falling
back to the wider behaviour; nothing was narrowed. No new shakedown data was used.

| finding | fallback |
|---|---|
| the checker exemption also accepted `tsc --build` (Vitest 5 `typecheck.build`), which writes build output runtime test files may load | only `--noEmit` runs are exempt; build mode is `global-subprocess` again |
| a type-only change in a project with type-check test files was a no-op that switched off the global safety rules; a runtime test file that runs `tsc` in a child process was missed (confirmed) | the change stays a no-op for its loaders but is "effective": `subprocess`, `uncovered`, `baseline-failed`, `generated-input` apply |
| a new file outside the included directories selected nothing, but it can take over the resolution of an existing import (`./x` -> `x.ts` instead of `x/index.ts`; confirmed) | every new type-relevant file selects every type-check test file of the project |
| with `preserveSymlinks` workspace packages keep their `node_modules` paths and were left out of the closures (confirmed) | the program counts as unknown (`typecheck-unknown`) |
| `typecheck-derived` fired only for files outside the program, although a source inside it can equally be the input of the build output | it fires for every tracked type-relevant file that is not a test file |
| `fs.cp` of a directory was recorded as a read of the directory, so writes deep below a tracked directory were not seen by the copier (confirmed) | the source of `cp`/`cpSync` is recorded like a recursive listing |
| the engine's own TypeScript was used when the project's could not be loaded | the program counts as unknown |
| a module that loses its last import/export becomes a script with global declarations | treated like a global declaration file |

Left as documented assumptions: generators fed by non-TypeScript inputs (YAML, GraphQL), and file
system functions captured before the engine patches `fs`.
Self-test: the `toy4` expectations follow (type-only changes now also select the baseline-failed
file and the build-output type-check file; one new case for a new file outside the included
directories).
