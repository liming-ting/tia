"""Per-project configuration (a small JSON file; every key is optional).

Documented keys (see README):
  python       interpreter of the project, relative to the arena (default ".venv/bin/python")
  pytest_args  arguments of the full-suite pytest command after `python -m pytest` (default [])
  env          extra environment variables for the baseline run (default {})
  xdist        number of pytest-xdist workers for the baseline run, 0 = serial (default 0)
  timeout      seconds allowed for the baseline run (default 7200)
  ignore       glob patterns of paths `select` ignores completely, e.g. generated files (default [])
  docs         extra glob patterns treated as documentation when no test read them (default [])
  run_all      extra glob patterns that always select every test (default [])
  cold_pass    re-run every test file in a fresh forked process, tests in reverse order, to expose state that
               crosses tests (caches, memoisation); true by default (see DEV_NOTES "Cross-test state")
  cold_workers cold runs at the same time; 0 = min(4, CPUs) (default 0)
  cold_orders  0 = automatic (default): 1 for a serial main pass, 2 under xdist; 1 = reverse order only; 2 = also
               forward order (narrower cross-test-state groups, twice the cold-pass cost)
  select_max_seconds  time limit of one `select` (0 = none, default); when it is reached the result is
               `run_all` with rule `time-limit` (the command line option --max-seconds overrides it)
"""
import json
import os
import re

DEFAULTS = {
    "python": ".venv/bin/python",
    "pytest_args": [],
    "env": {},
    "xdist": 0,
    "timeout": 7200,
    "ignore": [],
    "docs": [],
    "run_all": [],
    "cold_pass": True,
    "cold_workers": 0,
    "cold_orders": 0,
    "select_max_seconds": 0,
}

# Non-code files that cannot influence a pytest run unless a test reads them (and then the audit hook saw it):
# documentation, licences, changelogs, CI definitions and configuration of tools pytest never loads.
DOCS_LIKE = [
    "*.md", "*.rst", "*.adoc", "*.markdown", "docs/*", "doc/*",
    "LICENSE*", "LICENCE*", "COPYING*", "NOTICE*", "AUTHORS*", "CONTRIBUTORS*", "CHANGELOG*", "CHANGES*",
    "HISTORY*", "NEWS*", "CITATION*", "CODE_OF_CONDUCT*", "CONTRIBUTING*", "SECURITY*", "SUPPORT*",
    ".github/*", ".gitlab-ci.yml", ".gitlab/*", ".circleci/*", ".travis.yml", "azure-pipelines.yml",
    "appveyor.yml", ".readthedocs.yml", ".readthedocs.yaml", ".pre-commit-config.yaml", ".pre-commit-hooks.yaml",
    ".flake8", ".pylintrc", "pylintrc", "mypy.ini", ".mypy.ini", ".coveragerc", ".editorconfig", ".gitattributes",
    ".gitignore", ".git-blame-ignore-revs", ".mailmap", "codecov.yml", "codecov.yaml", ".codecov.yml",
    ".codecov.yaml", "ruff.toml", ".ruff.toml", ".isort.cfg", ".prettierrc*", ".yamllint*", ".markdownlint*",
    "typos.toml", "_typos.toml", ".typos.toml", ".dockerignore", "Dockerfile", ".devcontainer/*",
]

# Files that configure the project, pytest or the installed dependencies.
CONFIG_FILES = [
    "pyproject.toml", "setup.cfg", "setup.py", "pytest.ini", ".pytest.ini", "tox.ini", "noxfile.py",
    "requirements*.txt", "requirements/*", "constraints*.txt", "*.lock", "Pipfile", "Pipfile.lock",
    "environment.yml", "environment.yaml", "MANIFEST.in", ".python-version", "pixi.toml", "hatch.toml",
    # build configuration of compiled extensions: which sources go into which module, compiler flags
    "meson.build", "meson.options", "meson_options.txt", "CMakeLists.txt", "*.cmake", "Cargo.toml", "build.rs",
    "SConstruct", "SConscript",
]


# Files that configure a CI service. The service, not pytest, executes them; a local test run can only see them by
# reading them (then the recording has evidence). They take precedence over CONFIG_FILES (e.g. `*.lock` files
# that pin CI actions).
CI_FILES = [
    ".github/*", ".gitlab/*", ".circleci/*", ".buildkite/*", ".gitlab-ci.yml", ".travis.yml", "azure-pipelines.yml",
    "appveyor.yml", ".cirrus.yml", "bitbucket-pipelines.yml", "Jenkinsfile", ".woodpecker.yml", ".woodpecker/*",
]

# Files whose text is searched for the name of a changed non-code file nobody read (a reference there could make
# pytest, a plugin or the build backend read it at start-up or at install time).
REFERENCE_FILES = ["pyproject.toml", "setup.cfg", "setup.py", "tox.ini", "pytest.ini", ".pytest.ini", "MANIFEST.in",
                   "noxfile.py", "conftest.py", "hatch.toml", "pixi.toml"]


def load(path):
    cfg = dict(DEFAULTS)
    if path:
        with open(path) as fh:
            user = json.load(fh)
        unknown = set(user) - set(DEFAULTS) - {"comment", "_comment"}
        if unknown:
            raise SystemExit("unknown config keys: %s" % sorted(unknown))
        cfg.update({k: v for k, v in user.items() if k in DEFAULTS})
    return cfg


def _rx(globs):
    """Glob patterns -> regex. A pattern without '/' matches the basename anywhere; with '/' it is anchored at the
    repository root and '*' crosses directories."""
    parts = []
    for g in globs:
        if "/" in g:
            parts.append("^" + re.escape(g).replace(r"\*", ".*").replace(r"\?", "[^/]") + "$")
        else:
            parts.append(r"(^|/)" + re.escape(g).replace(r"\*", "[^/]*").replace(r"\?", "[^/]") + "$")
    return re.compile("|".join(parts)) if parts else None


class Matcher:
    def __init__(self, globs):
        self.rx = _rx(globs)

    def __call__(self, path):
        return bool(self.rx and self.rx.search(path))


def matchers(cfg):
    return {
        "ignore": Matcher(cfg["ignore"]),
        "docs": Matcher(DOCS_LIKE + list(cfg["docs"])),
        "config": Matcher(CONFIG_FILES),
        "ci": Matcher(CI_FILES),
        "refs": Matcher(REFERENCE_FILES),
        "run_all": Matcher(cfg["run_all"]),
    }


def arena_python(arena, cfg):
    p = cfg["python"]
    return p if os.path.isabs(p) else os.path.join(arena, p)
