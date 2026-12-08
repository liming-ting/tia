# tia — test impact analysis for pytest and Vitest

`tia` tells you which tests a change can break, so CI and coding agents can run those instead of the whole
suite. Once per commit of your default branch it makes one instrumented full run of the suite (the *baseline*)
and records which code every test executed and which files it read. For a change it then selects the tests
whose recorded code or files changed, adds a static safety net for what a recording cannot see (code that runs
at import time, code no test executed, new files), and says "run everything" whenever it cannot be sure:
dependency manifests and lockfiles, test-runner and build configuration, a changed environment, or no baseline
for the base commit. Selection never runs tests and never changes the checkout; the same input gives the same
answer.

Some changes touch code that hundreds of tests execute, so a selection based only on recordings stays large.
For those, and only those, `tia select --prune` asks a model (Claude Opus 5.5 by default) to remove the
candidates that cannot be affected. The model can only remove tests, never add them, it is never asked about a
"run everything" verdict, and if it fails, is late or gives an unusable answer, nothing is removed.

## Status

Research prototype, published as is under the MIT licence (`LICENSE`). It was measured on 14 open-source
projects before publication; `RESULTS.md` has the numbers, including where it did badly. In short:

* it is conservative: over 187 changes that break a test it missed the failing tests of 1 change, fewer than
  the other selectors we tried, including a frontier model asked directly (small samples: see `RESULTS.md`);
* it does not save the most time: on its own it skipped about 65% of test time on small and mid-sized projects
  and only 37–59% on two large ones, where asking a model directly skipped 84–99%;
* one known hole: sources in other languages that tests compile or load through another process (see
  "Known gaps" in `RESULTS.md`).

There is no package to install and no support; clone the repository and call the script.

```bash
git clone https://github.com/liming-ting/tia.git
```

## Requirements

* git, Python 3.10+ (the front end uses the standard library only; nothing to install).
* pytest projects: pytest 8 or newer on Python 3.10 or newer (3.12+ recommended: faster recorder).
* Vitest projects: Vitest 4 or newer on Node.js 20 or newer, default (non-browser) environments. Run
  `npm ci --legacy-peer-deps` once in `tia/vitest/` (the engine's own dependencies).
* For `--prune`: the `claude` command line (Claude Code) signed in, or any command you plug in with `--model-cmd`.

The command is `tia/cli/tia` (an executable Python script). The examples use `TIA=/path/to/tia/cli/tia`.

## Quick start: pytest

```bash
cd my-python-project                      # a git checkout, project virtualenv in .venv (or set "python" in the config)
echo '{"pytest_args": ["tests"]}' > tia-pytest.json      # the arguments of your CI's `python -m pytest ...` call

$TIA baseline --store ~/.tia-store --config tia-pytest.json   # at a clean commit: one full instrumented run
# ... edit code ...
$TIA select --store ~/.tia-store --config tia-pytest.json --json > selection.json
case $? in
  0) python -m pytest $(python3 -c "import json;print(' '.join(json.load(open('selection.json'))['selected']))") ;;
  *) python -m pytest tests ;;            # 2 = run everything, 1 = error: run everything
esac
```

`selected` holds pytest node ids (`tests/test_x.py::TestA::test_b[1]`) or whole test files. If it is empty and the
exit code is 0, no test can be affected by the change. Engine configuration keys are documented in
`tia/py/README.md` (`python`, `pytest_args`, `env`, `ignore`, `docs`, `run_all`, ...).

## Quick start: Vitest

```bash
cd my-ts-project                          # node_modules installed, Vitest runs with `npx vitest run`
echo '{"vitest_args": ["--project", "unit"]}' > tia-vitest.json   # optional: arguments of your full-suite run

$TIA baseline --store ~/.tia-store --config tia-vitest.json
# ... edit code ...
$TIA select --store ~/.tia-store --config tia-vitest.json --json > selection.json
case $? in
  0) files=$(python3 -c "import json;print(' '.join(json.load(open('selection.json'))['selected']))")
     [ -n "$files" ] && npx vitest run $files ;;
  *) npx vitest run ;;
esac
```

`selected` holds test files (Vitest selection is per file). Configuration keys: `tia/vitest/README.md`
(`vitest_bin`, `cwd`, `vitest_args`, `env`, `ignore`, `run_all`, ...). The engine is detected from the project
(Vitest config or a `vitest` dependency vs pytest/Python project files); force it with `--engine pytest|vitest`.

## Commands

```
tia baseline --store DIR [--config FILE] [--engine pytest|vitest] [--arena DIR]
tia select   --store DIR [--base REF] [--config FILE] [--json] [--prune [--model M] [--model-cmd CMD]]
tia explain  --store DIR [--base REF] [--config FILE] [--all]
tia prune    --from selection.json [--model M] [--model-cmd CMD] [--json]      # pruning step on a saved result
```

* `--store DIR` keeps one recording per commit (`DIR/<commit sha>/`). `select` uses the recording of the base
  commit: `git merge-base HEAD REF` with `--base REF`, otherwise `HEAD`. The change is everything between the base
  commit and the working tree (commits since the base, staged, unstaged and untracked files). No recording for
  the base commit means "run everything" (rule `no-baseline`).
* `--arena DIR` (default: the current directory) is the checkout.
* Output: a short summary, or with `--json` the unified JSON (`tia/CONTRACT.md`): `run_all`, `run_all_reasons`,
  `selected`, `groups` (why each test is selected: `reason` = `evidence` from the recording or `safety` from the
  safety net, with `rule`, `path`, `unit`, `detail`), `time` (share of the suite's recorded test time),
  `changed` (each changed file and its class), and, with `--prune`, `pruning` and `selected_before_prune`.
* **Exit codes: 0 = selection produced, 2 = run everything, 1 = error (run everything).** An error result has
  `status: error`, `run_all: true` and an empty `selected`: run the whole suite.
* `--max-seconds S` (default 600) bounds the whole `select`. The pytest engine receives the remaining time and,
  when it runs out, answers "run everything" (rule `time-limit`, exit 2); an engine that does not stop in time is
  killed (exit 1). For the pytest engine the limit can also be set in its config (`select_max_seconds`).
* `time_source` in the JSON says where `time` comes from: `engine` (durations recorded at baseline) or
  `front-end durations file`.
* `tia explain` prints, per changed file, which rule selected which tests (`--all` lists every test; tests the
  model removed are marked). It is computed by the front end from the engine's `groups` (`detail` carries the
  engine's text); the engines have no `explain` command of their own.

## Model pruning (`--prune`)

The policy is fixed:

1. the engine says "run everything" (or fails) → run everything; the model is never called;
2. the selection already skips at least 60% of the suite's recorded test time (`time.share` ≤ 0.40) → used as is;
3. otherwise the model receives the diff, the candidate tests grouped by test file with counts, and the engine's
   reason for each group, inspects the checkout read-only for a few minutes, and answers per test file:
   keep, drop, or keep only these tests. Its answer can only **remove** candidates.

Guard rails:

* **The answer cannot add tests**: it is intersected with the candidates; unknown names are ignored, a test list
  that matches no candidate keeps that file whole, and files the answer does not mention are kept (unless it
  explicitly says `"others": "drop"`).
* **Pinned tests always run** and are not offered to the model: tests in test files the change itself modifies
  (the test's own code changed; reasoning about it is no substitute for running it); tests the recording shows
  reading a changed non-code or configuration file (golden, data and config files can fail a test on any byte
  change, whatever the change means); and, for every changed source file, the selected test file that is its
  namesake (`foo.py` → `test_foo.py`/`foo_test.py`, `foo.ts` → `foo.test.ts`/`foo.spec.ts`/`foo.test-d.ts`,
  case-insensitive; for `index`, `__init__`, `main` and `mod` the directory name is used). The namesake test is the
  module's own unit test: when the engine's evidence already says it is affected, a textual judgement by the model
  must not override that. There is no rule by directory, which on flat layouts would pin the whole suite.
* **"No test affected" needs sentinels**: such a verdict removes every candidate at once, so one wrong step in the
  model's reasoning would remove all of them; the model must name the one to three candidates that most directly
  exercise the change, and those still run. A "prune" answer that keeps nothing is treated as malformed.
* **Failures keep everything**: timeout, spend limit, a model command that fails, an unparseable answer, or a
  checkout that changed while the model ran (`pruning.fallback` names the reason).
* **Limits per selection**: 600 s wall clock including the engine's time, and 3 USD (`claude` is started with
  `--max-budget-usd 2.50` because its budget is checked between turns); `--max-seconds` and `--max-usd` lower them.
* **Read-only model**: the default command runs `claude -p` with only the Read, Grep and Glob tools (no shell, so
  it cannot run tests, reach the network or write files) inside the checkout, with a short system prompt instead
  of the coding-agent one, medium reasoning effort, 5-minute prompt caching, and without MCP servers or slash
  commands. The transcript (`--transcript FILE`) is audited for test-runner and network commands and paths
  outside the checkout (`pruning.audit`); the checkout is compared before and after.

Model choice: `--model claude-opus-5-5` (default) or `--model claude-haiku-5-5` (much cheaper). Any other tool:
`--model-cmd 'my-command --flags'` gets the prompt on stdin (and in `$TIA_PROMPT_FILE`, model name in `$TIA_MODEL`),
runs in the checkout, and must print a final line with the JSON answer described in the prompt (Claude Code
`stream-json` output is also understood, which gives cost and audit). Defaults can be set in `<repo>/.tia.json`
(`{"model": "...", "model_cmd": "...", "max_usd": 1.0}`) or with `--cli-config FILE`.

### What the pruning step sends to the model provider

Only when the model is called (rule 3): the diff of the change (up to 10,000 characters inline), the names of the
candidate test files and tests and the engine's reasons (paths of changed files, function names), the lines of the
candidate test files where names touched by the change appear (the tool searches for them locally before the
call), and **whatever files of the checkout the model decides to read or search** while it works (source code,
tests, data files; the full candidate list and a long diff are written to `.git/tia-prune/` for it and deleted
after the call). With the default command this goes to Anthropic through Claude Code under your account's
terms. Nothing is sent for "run everything" verdicts, for small selections, or without `--prune`. If your code may
not leave your machines, do not use `--prune`, or plug in a local model with `--model-cmd`.

## CI recipe (GitHub Actions)

Build the baseline on every push to the default branch and keep the store in the Actions cache; on pull requests
restore the store and select against the merge base. Any exit code other than 0 runs the full suite.

```yaml
name: tests
on:
  push: {branches: [main]}
  pull_request:
jobs:
  baseline:
    if: github.event_name == 'push'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: {python-version: "3.12"}
      - run: python -m venv .venv && .venv/bin/pip install -e . pytest      # your usual install
      - run: git clone --depth 1 https://github.com/liming-ting/tia.git /opt/tia   # wherever you keep tia
      - run: /opt/tia/cli/tia baseline --store .tia-store --config tia-pytest.json
      - uses: actions/cache/save@v4
        with: {path: .tia-store, key: "tia-${{ github.sha }}"}

  test:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: {fetch-depth: 0}                       # needed for git merge-base
      - uses: actions/setup-python@v5
        with: {python-version: "3.12"}
      - run: python -m venv .venv && .venv/bin/pip install -e . pytest
      - run: git clone --depth 1 https://github.com/liming-ting/tia.git /opt/tia
      - id: base
        run: echo "sha=$(git merge-base HEAD origin/${{ github.base_ref }})" >> "$GITHUB_OUTPUT"
      - uses: actions/cache/restore@v4
        with: {path: .tia-store, key: "tia-${{ steps.base.outputs.sha }}"}
      - name: select and run
        run: |
          set +e
          /opt/tia/cli/tia select --store .tia-store --base origin/${{ github.base_ref }} \
              --config tia-pytest.json --json > selection.json
          code=$?
          set -e
          if [ "$code" -eq 0 ]; then
            tests=$(python3 -c "import json;print(' '.join(json.load(open('selection.json'))['selected']))")
            if [ -n "$tests" ]; then .venv/bin/python -m pytest $tests; else echo "no test affected"; fi
          else
            .venv/bin/python -m pytest tests                  # exit 2 (run everything) or 1 (error)
          fi
```

For pruning in CI add `--prune` and make `claude` available (for example `npm i -g @anthropic-ai/claude-code`
with an `ANTHROPIC_API_KEY` secret). For Vitest replace the install and test commands (`npx vitest run $files`).
A missing cache entry simply means "run everything" for that pull request. Keep the full suite on the default
branch (the baseline job runs it anyway).

## Recipe for coding agents

Tell the agent (for example in `AGENTS.md` or `CLAUDE.md`):

```
Before finishing a change, run `/path/to/tia/cli/tia select --store ~/.tia-store --json`.
- exit 0: run exactly the tests in "selected" (pytest node ids or Vitest files); if it is empty, no test is affected.
- exit 2 or 1: run the full test suite.
Use "groups" to explain why a test is selected (reason "evidence" = the test executed the changed code at
baseline; "safety" = static safety net) and "run_all_reasons" to explain a full run.
If the baseline is missing (rule no-baseline), build it at a clean commit with `tia baseline --store ~/.tia-store`.
```

An agent that already reasons about the code may skip `--prune` and prune the list itself, but it must not add
anything to a `run_all` verdict's opposite: when `tia` says "run everything", run everything.

## Limits

What forces "run everything" (exit 2):

* no baseline for the base commit in the store;
* dependency manifests and lockfiles (`pyproject.toml` dependency sections, `requirements*.txt`, `uv.lock`,
  `setup.py`/`setup.cfg`, `package.json`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, ...), installed
  dependencies or interpreter/Node version different from the baseline;
* test-runner and build configuration (`pytest.ini`, `tox.ini` sections pytest uses, pytest plugins of the repo,
  `tsconfig*.json`, `vite.config.*`, `vitest.config.*`, `vitest.workspace.*`, global setup files, `.env`,
  `forceRerunTriggers` matches) and any extra patterns configured as `run_all`;
* a non-code file that no test read at baseline and that is not documentation (`*.md`, `docs/`, `.github/`,
  licences ...), and, for Vitest, a new non-code file nothing references;
* engine errors (exit 1).

Other limits:

* Supported: pytest ≥ 8 on Python ≥ 3.10; Vitest ≥ 4 on Node ≥ 20, default environments. Not supported: Vitest
  browser mode, other test runners.
* Evidence is per test (pytest) or per test file (Vitest), recorded in one process: state shared between tests
  (caches filled by an earlier test), code run in subprocesses, and code run outside Vitest workers are seen only
  through the safety net or not at all — see the engines' READMEs for details.
* A baseline is valid for one commit and one installed environment; rebuild it on every commit of the default
  branch (it costs one instrumented full run: for Vitest about 1.8–2.3× the plain suite at the same number of
  workers on large suites, for pytest see `tia/py/README.md`; `tia baseline --timeout` defaults to 6 hours). The Vitest engine prints warnings
  after the baseline (test files that failed during it, programs started by the main process, projects
  without isolation): read them, they say which test files every later change will select.
* The 60% rule uses durations recorded at baseline, not your CI's real timings.
* Vitest: `select` uses the configuration recorded with the baseline; `--config` on `select` is accepted but
  ignored, so rebuild the baseline after changing the configuration file.
* Model pruning is a judgement, not a proof: it is the step that can miss a test. Without `--prune`, `tia` is
  deterministic and conservative.

## Files

* `cli/tia` — the command; `cli/tia_cli/engines.py` (engine detection, store, adapter to the unified JSON),
  `cli/tia_cli/prune.py` (pruning policy, guard rails, model call, audit), `cli/tia_cli/prune_prompt.txt` (the
  prompt), `cli/tia_cli/main.py` (commands, output, exit codes).
* `py/` — pytest engine (`tia-py`), `vitest/` — Vitest engine (`tia-vitest`), `CONTRACT.md` — the interface
  between engines and front end.
* `RESULTS.md` — measured results and known gaps; `py/DEV_NOTES.md`, `vitest/DEV_NOTES.md` — development
  notes (why each rule exists; they mention scripts and data of the evaluation, which are not in this
  repository); `LICENSE` — MIT.
