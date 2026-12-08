# tia — shared contract between the engines and the command-line front end (Phase 2)

Owner: the lead. Engine developers (`tia/py`, `tia/vitest`) produce this; the front end
(`tia/cli`) consumes it. Change it only by asking the lead (say so in your report); do not
diverge silently.

## Commands every engine provides

```
<engine> baseline --arena DIR --store DIR [--config FILE]
<engine> select   --arena DIR --store DIR [--base REF] [--config FILE] --json
```

- `baseline` makes one instrumented full run at the clean `HEAD` of the checkout and stores the
  recording under `<store>/<commit sha>/`. Several commits can live in one store.
- `select` never runs tests and never modifies the checkout.
  - base commit = `git merge-base HEAD REF` when `--base REF` is given, otherwise `HEAD`;
  - the change = everything that differs between the base commit and the working tree
    (committed since the base, staged, unstaged, and untracked files that are not ignored);
  - no recording for the base commit in the store ⇒ `run_all` with rule `no-baseline`.
- The Phase 1 flags (`--out`, `--baseline`) keep working so the Phase 1 harness still runs.

## `select --json` output (schema_version 2)

```json
{
  "schema_version": 2,
  "engine": "pytest",
  "status": "ok",
  "base": {"commit": "<sha of the recording used>", "ref": "<--base value or null>"},
  "granularity": "tests",
  "run_all": false,
  "run_all_reasons": [],
  "selected": ["tests/test_x.py::test_a", "..."],
  "groups": [
    {"reason": "evidence", "rule": "executed-block", "path": "pkg/mod.py",
     "unit": "Class.method", "detail": "", "tests": ["..."]},
    {"reason": "safety", "rule": "load-level", "path": "pkg/mod.py",
     "unit": "CONSTANT", "detail": "names: CONSTANT", "tests": ["..."]}
  ],
  "time": {"selected_s": 12.3, "total_s": 98.7, "share": 0.125},
  "changed": [{"path": "pkg/mod.py", "class": "source"}],
  "seconds": 0.21
}
```

- `status`: `ok` or `error` (with `error` text). On `error` the caller runs everything; an
  error result carries `run_all: true`, `run_all_reasons: [{"path": null, "rule": "error", ...}]`
  and an empty `selected` (empty here does not mean "nothing to run"), and `time: null`.
- Time limit (Phase 3 amendment, pytest engine): `select --max-seconds S` makes the engine
  stop itself and answer `status: ok`, `run_all: true` with rule `time-limit` (universe in
  `selected`). The front end passes its remaining time this way to engines whose `select
  --help` lists `--max-seconds`; engines without it are killed at the limit (`status: error`).
- `granularity`: `tests` (pytest node ids) or `files` (test files; Vitest).
- `run_all`: true means "run the whole suite"; `selected` then holds the whole universe and
  `run_all_reasons` lists `{path, rule, detail}` for every rule that forced it. The front end
  never asks a model about a `run_all` result.
- `groups`: why each test is selected. `reason` is `evidence` (the recording shows the test
  executed the changed unit or read the changed file) or `safety` (the safety net). Every
  selected test appears in at least one group unless `run_all` is true. Lists are not truncated.
- `time`: from the durations recorded at baseline: time of the selected tests, of the whole
  suite, and their ratio. The front end uses `share` for the "skips at least 60%" rule, so it
  must be present whenever `status` is `ok`.
- `precise`, `safety`, `safety_reasons` (Phase 1 fields) stay in the output unchanged.

## What the front end adds (`tia select --prune`)

```json
"pruning": {"called": true, "model": "claude-opus-5-5", "candidates": 412, "kept": 37,
            "dropped": 375, "seconds": 14.2, "cost_usd": 0.05, "fallback": null}
```

`selected` in the front end's output is the final list after pruning; `selected_before_prune`
keeps the engine's list. `fallback` names the reason when the model's answer was not used
(timeout, unusable answer, budget), in which case nothing is dropped.
