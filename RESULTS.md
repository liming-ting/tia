# Measured results

This file summarises the experiments that were run on `tia` before it was published, including the places
where it did badly. All numbers come from test sets we built and scored ourselves. Nobody else has reproduced
them, and the samples are small. Read "Limits of these numbers" before relying on any of them.

## Short version

* **Missed failures.** Over 187 changes that break at least one test (157 on twelve small and mid-sized
  projects, 30 on two large ones), `tia` without a model missed the failing tests of **1** change. On the same
  changes, Claude Opus 5.5 asked directly to pick the tests missed 4, and 2 when one fixed rule was added to
  it ("run everything when a dependency manifest, lockfile or test configuration file changes").
* **Time saved.** `tia` alone skipped about 65% of test time on the smaller projects, but only 59% and 37% on
  the two large ones. Asking the model directly skipped 84–99%.
* **With `--prune`.** 73–84% skipped on the smaller projects and 65–81% on the large ones, with no extra
  misses when the model was Opus 5.5 or Sonnet 5.5.
* **Verdict.** `tia` was the most conservative selector we tested, and it is cheap and fast. It is **not** the
  best overall: on the large projects it saved too little time on its own, and `tia` plus a model did not beat
  "model plus one rule". Treat it as a safety-first selector, not as the way to save the most CI time.

## What was compared

| name in the tables | what it is |
|---|---|
| `tia` | this tool, no model |
| `tia --prune` | this tool, then a model removes candidates that cannot be affected (Claude Opus 5.5, Sonnet 5.5 or Haiku 5.5) |
| model alone | Claude Opus 5.5 through Claude Code in the checkout (read, search and shell tools; told not to run tests), asked which test files have to run |
| model + one rule | the same selections, replaced by "run everything" when the change touches a dependency manifest, lockfile or test/build configuration file. Computed from the model's records, not run separately |
| pytest-testmon, pytest-impacted | open-source selectors for pytest (pytest-testmon 2.4.1) |
| `vitest --changed`, Vitest recorded dependencies | what Vitest offers on its own (`--changed`, and its recorded module graph in Vitest 5.1) |

A change is **missed** when it makes at least one test fail and none of the selected tests fails. **Skipped**
is the share of the suite's recorded test time that was not selected; higher saves more. Every selector ran
three times per change; the tables show the first run. Changes were of two kinds: real bug fixes from the
project's history applied in reverse (so a known test fails), and changes written to probe hard cases
(dependency pins, data and configuration files, code that runs at import time, code used by most tests).
Every answer was verified by running the whole suite.

## Twelve small and mid-sized projects (blind test, 205 changes)

pytest: black, fastapi, networkx, astroid, datasette, sphinx. Vitest: hono, redux-toolkit, vue core, unocss,
es-toolkit, jotai. Five of the twelve (datasette, sphinx, unocss, es-toolkit, jotai) were never used while
the tool was developed. The tool was frozen before the changes and their answers were released.

Changes that break a test (78 on pytest projects, 79 on Vitest projects):

| selector | pytest: missed | pytest: skipped (mean) | Vitest: missed | Vitest: skipped (mean) | model cost per change | time to select (median) |
|---|---|---|---|---|---|---|
| `tia` | 0 of 78 | 64% | 0 of 79 | 65% | none | 0.7 s / 1.8 s |
| `tia --prune`, Opus 5.5 | 0 | 84% | 0 | 73% | $0.029 / $0.012 | 0.8 s / 1.9 s |
| `tia --prune`, Sonnet 5.5 | 0 | 82% | 0 | 74% | $0.011 / $0.004 | 0.8 s / 1.9 s |
| `tia --prune`, Haiku 5.5 | 1 | 74% | 0 | 72% | $0.001 / under $0.001 | 0.8 s / 1.9 s |
| model alone (Opus 5.5) | 3 | 89% | 0 | 89% | $0.044 / $0.049 | 12.9 s / 15.3 s |
| model + one rule | 1 | 84% | 0 | 80% | $0.042 / $0.041 | 12.2 s / 13.7 s |
| pytest-testmon | 8 | 79% | – | – | none | 3.1 s |
| pytest-impacted | 15 | 28% | – | – | none | 1.9 s |
| `vitest --changed` | – | – | 4 | 56% | none | 2.0 s |
| Vitest recorded dependencies | – | – | 1 | 55% | none | 0.5 s |

Where two values are given they are pytest / Vitest. With `--prune` the model was called for 36% (pytest) and
19% (Vitest) of these changes; the median time is low because most selections never reach the model, and the
slowest tenth took 19–24 s with Opus 5.5. With 0 misses out of 78 the true miss rate could still be as high
as about 5% (95% confidence interval 0.0%–4.7%).

On the 48 changes that break nothing, `tia` skipped 45% (pytest) and 77% (Vitest) and the model alone 98% and
96%. `tia` answered "run everything" for 6–11% of the breaking changes and for 33% of the harmless pytest
changes.

A commercial test impact analysis product was also run on this set. Its numbers are left out of this file:
terms of service often restrict publishing benchmark results for a named product, and we did not check that.

The code in this repository is a later version than the one measured above (see the next section). The later
version was run again on the same 205 changes, without a model: 0 missed, and 66% (pytest) and 67% (Vitest)
skipped on the breaking changes. That second run was not blind, because the answers were public by then.

## Two large projects (30 breaking changes)

After the blind test the tool was hardened on three other large projects (used for development only), frozen
again, and then measured once on two projects it had never seen:

* **mypy** (pytest, 15,242 tests, about 16 minutes with 4 workers);
* **Effect** (Vitest, 918 test files, about 22,000 tests, 5–6 minutes with 4 workers).

15 breaking changes and 5 harmless ones per project.

| selector | mypy: missed | mypy: skipped | Effect: missed | Effect: skipped | model cost per change | time to select (median) |
|---|---|---|---|---|---|---|
| `tia` | 1 of 15 | 59% | 0 of 15 | 37% | none | 4.0 s / 1.0 s |
| `tia --prune`, Opus 5.5 | 1 | 81% | 0 | 65% | $0.031 / $0.054 | 4.2 s / 14.7 s |
| `tia --prune`, Sonnet 5.5 | 1 | 81% | 0 | 68% | $0.009 / $0.018 | 4.2 s / 7.7 s |
| `tia --prune`, Haiku 5.5 | 1 | 69% | 0 | 56% | $0.001 / $0.001 | 4.2 s / 8.8 s |
| model alone (Opus 5.5) | 1 | 84% | 0 | 99% | $0.035 / $0.066 | 12.3 s / 16.5 s |
| model + one rule | 1 | 84% | 0 | 87% | $0.035 / $0.045 | 12.3 s / 15.4 s |
| pytest-testmon | 2 | 56% | – | – | none | 5.5 s |
| `vitest --changed` | – | – | 2 | 48% | none | 5.2 s |
| Vitest recorded dependencies | – | – | 2 | 48% | none | 0.6 s |

Where two values are given they are mypy / Effect. With 15 changes per project one miss is a rate anywhere
between 1% and 30% (95% confidence interval), so these columns cannot rank the selectors on safety.

Wall-clock time was also measured on 5 breaking changes per project (time to select plus time to run the
selected tests, compared with the full suite). All three selectors caught all 5 failures in both projects.

| selector | mypy: time saved | Effect: time saved |
|---|---|---|
| `tia` | 53% | 30% |
| `tia --prune`, Opus 5.5 | 96% | 68% |
| model + one rule | 74% | 65% |

The one-off cost: the recording run took 45 minutes on mypy (2.8 times its plain suite) and 6.8 minutes on
Effect (1.1 times). It has to be repeated for every commit selections are made against. Writing the
configuration took about a minute per project.

## Known gaps

* **The one miss.** A two-line change to a C source file in mypy (`mypyc/lib-rt/str_ops.c`) broke one test.
  `tia` selected 148 tests of the right test module but not the failing one. The most likely cause, not
  verified, is that the file reaches that test through a compiler started in another process, which the
  recording does not attribute to the test. Sources in other languages that tests compile or load through
  another process should be listed under `run_all` in the configuration.
* **Vitest projects without isolation.** Effect runs most of its test files with `isolate: false`. For 13 of
  the 20 changes `tia` then had to select 580–717 of the 918 test files, which is why it skipped only 37%.
* **Low saving on changes that break nothing** on pytest projects, and "run everything" for a third of them
  in the blind test.
* **Different recordings can give different selections.** Each change was selected twice on one recording and
  once on a second, independently made recording of the same commit. The two recordings gave the same selection
  for 90–100% of the breaking changes in the blind test, but for 73% on mypy and 20% on Effect. None of the
  differences caused a miss.
* **Pruning with a small model.** Haiku 5.5 removed a failing test in one of 78 pytest changes (in two of 78
  when all three runs are counted).
* **Our own pass marks.** The pass marks were written down before each experiment. On the large projects the
  tool passed on setup cost and on missed failures and failed on time saved (below 60% skipped in both
  projects) and on value against "model + one rule".

## Limits of these numbers

* The test sets, the answers and the scoring were made by the same people as the tool, with AI coding agents
  doing most of the work. The blind procedure (tool frozen before the changes were released) was ours too.
* Part of the changes were written on purpose to be hard for selectors; real change streams contain a much
  smaller share of such changes, so the rates above are not what you would see in day-to-day work.
* Fourteen projects, two test runners, one machine (4 virtual CPUs). Large monorepos, other runners, browser
  tests and flaky suites were not measured.
* Model results are for the model versions available in December 2026, at medium reasoning effort, with costs
  as reported by Claude Code.
* Other commercial products were not tested.
* The code was written by AI coding agents under human direction and has had no outside review. Read it and
  try it on your own project before you depend on it.
