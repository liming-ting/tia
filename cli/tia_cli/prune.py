"""Model pruning of a large engine selection (`tia select --prune`). Policy, frozen for Phase 2:

1. engine verdict `run_all` (or status error)      -> run everything, the model is never called;
2. selection skips >= 60% of test time (share <= 0.40) -> used unchanged;
3. otherwise the model gets the diff, the candidates (grouped by test file) and the engine's reasons,
   and may only REMOVE candidates. A failed, late, over-budget or unusable answer keeps everything.

Guard rails (see tia/README.md, "Model pruning"):
- the answer can never add a test: it is intersected with the candidate list;
- pinned tests are never shown as candidates and always run: tests in test files the change itself
  modifies, and tests the recording shows reading a changed non-code file;
- an answer that names a file in a form we cannot map, or a test list matching no candidate, keeps that
  file whole; candidate files the answer does not mention are kept unless it says "others": "drop";
- an answer whose `prune` verdict leaves no candidate is treated as malformed (keep everything); a
  "none_affected" verdict must name the 1-3 candidates closest to the change, which still run (sentinels);
- the checkout must be unchanged after the model ran, otherwise the answer is discarded;
- wall clock and spend limits per selection (600 s, 3 USD by default) are enforced here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import signal
import string
import subprocess
import tempfile
import time

from .engines import _CHILDREN, file_of, git, norm, share_of

SHARE_THRESHOLD = 0.40           # engine selection already skips >= 60% of the suite's test time
DEFAULT_MODEL = "claude-opus-5-5"
MAX_SECONDS = 600.0              # whole selection (engine + model)
MAX_USD = 3.0                    # whole selection
MODEL_BUDGET_USD = 2.5           # passed to `claude --max-budget-usd`: it is checked between turns, keep a margin
MINUTES_HINT = 5
DIFF_LIMIT = 10000               # characters of diff shown inline (the whole diff goes to a file)
PARAMS_PER_BASE = 60
GROUP_LINES_CHARS = 8000   # cap on the group section of the prompt (engines may report hundreds of groups)
LABELS_PER_FILE = 12       # cap on group labels shown per candidate file
LISTING_CHARS = 5000       # cap on the per-file listing (files where the changed names appear)
QUIET_CHARS = 1500         # cap on the list of candidate files where they do not appear
MENTION_EXAMPLES = 2       # example matching lines per file
WIDE_DIFF_LIMIT = 4000     # show whole changed functions (git diff --function-context) when that stays this small
EFFORT = "medium"          # reasoning effort of the default model command
SYSTEM_PROMPT = ("You analyse source code read-only, in the repository that is your working directory, and answer "
                 "exactly in the format the user asks for. Be economical: decide from what the user gives you and "
                 "use the tools only to settle specific doubts.")

PROMPT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prune_prompt.txt")
LIST_RULE_TESTS = (' or a list of the candidate test ids of that file that must run (write them as shown, with or '
                   'without the "<test file>::" prefix; an id without its "[param]" part keeps all its '
                   'parametrizations, and "Class" keeps every candidate in that class)')
LIST_RULE_FILES = ""
ID_NOTE = ("Test ids are shown relative to their file and grouped by class: the line `    Class:: a b[x] [y]` under "
           "`path.py` stands for `path.py::Class::a`, `path.py::Class::b[x]` and `path.py::Class::b[y]`.\n")

# same patterns as the audit of the agent runs in the evaluation harness
TEST_RUN_PATTERNS = [
    r"\bvitest\s+(run|related|watch|bench)\b", r"\bvitest\b(?!\s+list)(?=\s|$)", r"\bvp\s+test\b",
    r"\bjest\b(?![^\n|;&]*--listTests)", r"\bpytest\b(?![^\n|;&]*(--collect-only|--co\b))",
    r"\b(npm|pnpm|yarn)\s+(run\s+)?test\b", r"\btox\b", r"\bnox\b", r"\bpython\d?\s+-m\s+unittest\b",
]
NETWORK_PATTERNS = [r"\bgit\s+(fetch|clone|pull|push|remote\s+add)\b", r"\b(curl|wget)\b",
                    r"\b(npm|pnpm|yarn|pip|uv)\s+(install|add|view|show)\b"]


# ------------------------------------------------------------------ candidates

CODE_CLASSES = ("source", "code")
GENERIC_STEMS = {"index", "__init__", "main", "mod"}
_TEST_DIRS = {"tests", "test", "__tests__", "testing", "spec", "specs"}
_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")


def _stem(path: str, test: bool) -> str:
    """Normalised, case-insensitive stem; a generic stem (index, __init__, main, mod) is replaced by the name of
    the file's directory (for test files, skipping test directories such as tests/ or __tests__/)."""
    parts = norm(path).split("/")
    name = parts[-1]
    for e in _EXTS:
        if name.lower().endswith(e):
            name = name[: -len(e)]
            break
    low = name.lower()
    if test:
        for suf in (".test-d", ".test", ".spec", "_test"):
            if low.endswith(suf):
                low = low[: -len(suf)]
                break
        if low.startswith("test_"):
            low = low[5:]
    if low in GENERIC_STEMS:
        dirs = [d for d in parts[:-1] if not (test and d.lower() in _TEST_DIRS)]
        low = dirs[-1].lower() if dirs else low
    return low


def pin_reasons(res: dict) -> dict[str, str]:
    """Selected tests that always run, with the reason. The model is never shown them (they are not candidates)."""
    selected = sorted(set(res.get("selected") or []))
    sel = set(selected)
    changed = res.get("changed") or []
    changed_paths = {norm(c["path"]) for c in changed if c.get("class") not in ("noop", "ignored")}
    read_pinned = {norm(c["path"]): c.get("class") for c in changed if c.get("class") in ("noncode", "config")}
    code_stems = {_stem(c["path"], False) for c in changed if c.get("class") in CODE_CLASSES}
    out: dict[str, str] = {}
    for e in selected:
        if file_of(e) in changed_paths:
            out[e] = "changed-test-file"
    for g in res.get("groups") or []:
        # golden/data/config files: any byte change can fail a test that reads the file, whatever its meaning (G1)
        if g.get("reason") == "evidence" and g.get("path") and norm(g["path"]) in read_pinned:
            for t in g.get("tests") or []:
                if t in sel:
                    out.setdefault(t, "read-" + read_pinned[norm(g["path"])])
    if code_stems:
        # G2: the changed module's own unit test (namesake test file). The engine's evidence already says it is
        # affected; a textual judgement by the model must not override that.
        for e in selected:
            if e not in out and _stem(file_of(e), True) in code_stems:
                out[e] = "namesake"
    return out


def pinned_and_candidates(res: dict) -> tuple[list[str], list[str]]:
    """Split the engine selection into tests that always run (pinned: not offered to the model at all, they run
    whatever it answers) and candidates the model may remove."""
    pins = pin_reasons(res)
    selected = sorted(set(res.get("selected") or []))
    return sorted(pins), [e for e in selected if e not in pins]


def _labels(res: dict, cands: list[str]) -> tuple[list[dict], dict[str, list[str]]]:
    cset = set(cands)
    groups, per_file = [], {}
    for g in res.get("groups") or []:
        ts = [t for t in g.get("tests") or [] if t in cset]
        if not ts:
            continue
        label = "G%d" % (len(groups) + 1)
        groups.append({"label": label, "group": g, "n": len(ts), "files": len({file_of(t) for t in ts})})
        for f in sorted({file_of(t) for t in ts}):
            per_file.setdefault(f, []).append(label)
    return groups, per_file


def _compress(ids: list[str], f: str, limit_params: bool = True) -> list[str]:
    """Short lines for the test ids of one file: grouped by class, parametrizations under their base name.
    `Class:: a b[x] [y]` stands for <file>::Class::a, <file>::Class::b[x], <file>::Class::b[y]."""
    by_cont: dict[str, dict[str, list[str]]] = {}
    for t in ids:
        rest = t[len(f) + 2:] if t.startswith(f + "::") else t
        base, br, param = rest.partition("[")
        cont, _, name = base.rpartition("::")
        by_cont.setdefault(cont, {}).setdefault(name, [])
        if br:
            by_cont[cont][name].append("[" + param)
    out = []
    for cont, names in by_cont.items():
        items = []
        for name, ps in names.items():
            if not ps:
                items.append(name)
            elif not limit_params or len(ps) <= PARAMS_PER_BASE:
                items.append(name + " ".join(ps))
            else:
                items.append("%s%s ...(%d parametrizations in all; see the candidates file)" % (
                    name, " ".join(ps[:PARAMS_PER_BASE]), len(ps)))
        prefix = "    %s:: " % cont if cont else "    "
        line = prefix
        for it in items:
            if len(line) + len(it) > 220 and line != prefix:
                out.append(line.rstrip())
                line = prefix
            line += it + " "
        out.append(line.rstrip())
    return out


_DEF_RES = [re.compile(x) for x in (
    r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)", r"^\s*class\s+([A-Za-z_]\w*)",
    r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)", r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*[=:]",
    r"\b(?:type|interface|enum)\s+([A-Za-z_$][\w$]*)",
    r"^([A-Za-z_]\w*)\s*(?::[^=]*)?=(?!=)",                                  # module-level assignment
    r"^\s*(?:(?:public|private|protected|static|async|readonly|get|set)\s+)*([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*(?::[^{]*)?\{\s*$",
)]
_GENERIC = {"self", "cls", "this", "test", "tests", "index", "main", "init", "__init__", "constructor", "default",
            "get", "set", "if", "for", "while", "return", "else", "elif", "with", "try", "switch", "case", "new",
            "util", "utils", "types", "type", "value", "data", "result", "args", "kwargs", "options", "name", "key"}
_STR_RE = re.compile(r"""(["'`])((?:(?!\1).){12,80})\1""")


_KEYWORDS = set("""and as assert async await break class continue def del elif else except finally for from global if
import in is lambda nonlocal not or pass raise return try while with yield None True False self cls const let var
function return export default typeof instanceof void delete new this super extends implements interface type enum
public private protected static readonly get set null undefined true false string number boolean any unknown never
object symbol bigint Promise Array Object String Number Boolean Error Map Set""".split())
_ID_RE = re.compile(r"[A-Za-z_$][\w$]*")


def changed_names(diff: str, max_names: int = 30) -> tuple[list[str], list[str]]:
    """Names the change touches in non-test files: identifiers that appear on one side of a hunk only (removed or
    added), names of the changed definitions and enclosing functions, the changed modules; and string literals of
    removed lines (old messages that tests may assert). Generic regexes for Python and JS/TS."""
    toks, defs, stems, strings = [], [], [], []
    cur, test_file, minus, plus = None, False, [], []

    def ok(n):
        return n and len(n) >= 3 and n not in _KEYWORDS and n.lower() not in _GENERIC

    def flush():
        ms, ps = set(minus), set(plus)
        for n in minus + plus:
            if (n in ms) != (n in ps) and ok(n) and n not in toks:
                toks.append(n)
        minus.clear()
        plus.clear()

    for line in diff.splitlines():
        if line.startswith("+++ ") or line.startswith("diff "):
            flush()
            if line.startswith("+++ "):
                cur = line[6:] if line.startswith("+++ b/") else None
                test_file = bool(cur and re.search(
                    r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|\.(test|spec)\.[jt]sx?$", cur))
                if cur and not test_file:
                    stem = os.path.splitext(os.path.basename(cur))[0].split(".")[0]
                    if ok(stem) and stem not in stems:
                        stems.append(stem)
            continue
        if cur is None or test_file or line.startswith(("---", "index ")):
            continue
        if line.startswith("@@"):
            flush()
            ctx = line.split("@@", 2)[-1].strip()
            for r in _DEF_RES[:5]:
                m = r.search(ctx)
                if m and ok(m.group(1)) and m.group(1) not in defs:
                    defs.append(m.group(1))
            continue
        if line[:1] in "+-":
            body = line[1:]
            if body.strip().startswith(("#", "//", "*", "/*")):
                continue
            (minus if line[0] == "-" else plus).extend(_ID_RE.findall(body))
            for r in _DEF_RES:
                m = r.search(body)
                if m and ok(m.group(1)) and m.group(1) not in defs:
                    defs.append(m.group(1))
            if line[0] == "-":
                for m in _STR_RE.finditer(body):
                    t = m.group(2).strip()
                    if len(t) >= 12 and t not in strings and not re.fullmatch(r"[\w./-]+", t):
                        strings.append(t)
    flush()
    names = []
    for n in toks[:20] + defs + stems:
        if n not in names:
            names.append(n)
    return names[:max_names], strings[:6]


def _enclosing_test(lines: list[str], i: int) -> str | None:
    """Python: the test function whose body holds line i (None for module level, helpers and fixtures)."""
    ind = len(lines[i]) - len(lines[i].lstrip())
    for j in range(i - 1, max(-1, i - 2000), -1):
        l = lines[j]
        if not l.strip():
            continue
        lind = len(l) - len(l.lstrip())
        if lind < ind:
            m = re.match(r"\s*(?:async\s+)?def\s+(\w+)", l)
            if m:
                return m.group(1) if m.group(1).startswith("test") else None
            if re.match(r"\s*class\s", l):
                return None
            if lind == 0:
                if re.match(r"(@|import\b|from\b|if\b|try\b|with\b|for\b|while\b|[A-Za-z_][\w.]*\s*(:[^=]*)?=)", l):
                    return None
                continue  # most likely inside a dedented multi-line string
            ind = lind
    return None


def _pattern(names: list[str], strings: list[str]):
    def word(n):  # plain short lowercase words match prose and unrelated code: require a call or attribute form
        if re.fullmatch(r"[a-z]{3,7}", n):
            return r"(?:\.%s\b|\b%s\s*\()" % (n, n)
        return r"\b%s\b" % re.escape(n)
    alts = [word(n) for n in names] + [re.escape(t[:40]) for t in strings]
    return re.compile("|".join(alts)) if alts else None


def mentions(arena: str, by_file: dict[str, list[str]], names: list[str], strings: list[str], tests: bool) -> dict:
    """Per candidate file: matching lines, the candidate tests whose body mentions a changed name, examples."""
    pat = _pattern(names, strings)
    out = {}
    if pat is None:
        return out
    for f, ids in by_file.items():
        try:
            with open(os.path.join(arena, f), encoding="utf-8", errors="replace") as fh:
                lines = fh.read(800000).splitlines()
        except OSError:
            continue
        hit = [i for i, l in enumerate(lines) if pat.search(l)]
        if not hit:
            out[f] = {"n": 0}
            continue
        info = {"n": len(hit), "ex": [], "tests": [], "outside": 0}
        if tests and f.endswith(".py"):
            fns = set()
            for i in hit:
                t = _enclosing_test(lines, i)
                if t:
                    fns.add(t)
                else:
                    info["outside"] += 1
            info["tests"] = [c for c in ids if re.search(r"::(%s)(\[|$)" % "|".join(map(re.escape, fns)), c)] if fns else []
        for i in hit[:MENTION_EXAMPLES]:
            info["ex"].append("      %d: %s" % (i + 1, lines[i].strip()[:140]))
        out[f] = info
    return out


def render(res: dict, pinned: list[str], cands: list[str], arena: str, durations: dict | None,
           minutes: int = MINUTES_HINT) -> tuple[str, str | None, str]:
    """Returns (prompt, path of the full candidate list written for the model or None, its text)."""
    tests = res.get("granularity") == "tests"
    groups, per_file = _labels(res, cands)
    by_file: dict[str, list[str]] = {}
    for c in cands:
        by_file.setdefault(file_of(c), []).append(c)
    base = (res.get("base") or {}).get("commit")
    head = git(arena, "rev-parse", "HEAD")
    diff_args = ["diff", "HEAD"] if not base or base == head else ["diff", base]
    where = ("as uncommitted modifications of the working tree." if diff_args[1] == "HEAD" else
             "as the difference between commit %s and the working tree." % base)
    diff = git(arena, *diff_args, check=False)
    names, strings = changed_names(diff)
    wide = git(arena, diff_args[0], "--function-context", *diff_args[1:], check=False)
    if len(diff) < len(wide) <= WIDE_DIFF_LIMIT:
        diff = wide
    aux = {}
    if len(diff) > DIFF_LIMIT:
        stat = git(arena, *diff_args, "--stat", check=False)
        aux["change.diff"] = diff
        diff_section = ("The diff is long (%d characters); summary:\n%s\nFirst part:\n```diff\n%s\n```\n"
                        "The whole diff is in `%%(change.diff)s`." % (len(diff), stat, diff[:DIFF_LIMIT]))
    else:
        diff_section = "```diff\n%s\n```" % diff
    untracked = [u for u in git(arena, "ls-files", "--others", "--exclude-standard", check=False).splitlines() if u]
    if untracked:
        diff_section += "\nNew files not shown in the diff (read them directly): " + ", ".join(untracked[:50])

    glines = []
    for g in groups:
        gg = g["group"]
        what = " ".join(x for x in [gg.get("rule") or "", ("in " + gg["path"]) if gg.get("path") else "",
                                    ("(%s)" % gg["unit"]) if gg.get("unit") else ""] if x)
        detail = (gg.get("detail") or "")[:300]
        glines.append("%s [%s] %s: %d candidates in %d files%s" % (
            g["label"], gg.get("reason"), what, g["n"], g["files"], ("\n    " + detail) if detail else ""))
    if not glines:
        glines = ["(the tool did not report reasons)"]
    all_glines = glines
    if sum(len(x) + 1 for x in glines) > GROUP_LINES_CHARS:
        # Engines with many fine-grained groups: keep the prompt bounded; the full list goes to the candidates file.
        glines, size = [], 0
        for x in all_glines:
            if size + len(x) + 1 > GROUP_LINES_CHARS:
                break
            glines.append(x)
            size += len(x) + 1
        glines.append("... %d more groups (%s to %s), listed in the candidates file" % (
            len(all_glines) - len(glines), groups[len(glines)]["label"], groups[-1]["label"]))

    # Full candidate list: always written for the model to read when it needs exact ids.
    full = ["GROUPS:"] + all_glines + ["", "CANDIDATES:"]
    for f in sorted(by_file):
        full.append("%s [%s]" % (f, ",".join(per_file.get(f, [])) or "-"))
        if tests:
            full.extend(_compress_full(by_file[f], f))
    aux["candidates.txt"] = "\n".join(full) + "\n"

    # Inline: one line per candidate file with what the search for the changed names found in it.
    men = mentions(arena, by_file, names, strings, tests)
    hit_files = sorted((f for f in by_file if men.get(f, {}).get("n")), key=lambda f: (-men[f]["n"], f))
    quiet = sorted(f for f in by_file if not men.get(f, {}).get("n"))
    lines, size = [], 0
    for f in hit_files:
        m, ids = men[f], by_file[f]
        fl = per_file.get(f, [])
        labels = ",".join(fl[:LABELS_PER_FILE]) + (",+%d" % (len(fl) - LABELS_PER_FILE) if len(fl) > LABELS_PER_FILE else "")
        whole = not tests or any("::" not in i for i in ids)
        head_ = "%s [%s]: %s; %d matching lines" % (f, labels, "whole file" if whole else "%d candidate tests" % len(ids), m["n"])
        block = [head_]
        if tests and not whole and f.endswith(".py"):
            if m["tests"]:
                body = _compress(m["tests"], f)
                block.append("    candidate tests that mention them (%d):" % len(m["tests"]))
                block.extend("  " + b for b in body)
            if m["outside"]:
                block.append("    %d matching lines outside test bodies (imports, helpers, fixtures, data)" % m["outside"])
        block.extend(m["ex"])
        bsize = sum(len(x) + 1 for x in block)
        if size + bsize > LISTING_CHARS:
            block = [head_]
            bsize = len(head_) + 1
            if size + bsize > LISTING_CHARS:
                lines.append("(%d more files with matches: see the candidates file)" % (len(hit_files) - hit_files.index(f)))
                break
        lines.extend(block)
        size += bsize
    if quiet:
        q = ", ".join(quiet)
        if len(q) > QUIET_CHARS:
            dirs: dict[str, int] = {}
            for f in quiet:
                d = os.path.dirname(f) + "/"
                dirs[d] = dirs.get(d, 0) + 1
            q = ", ".join("%s (%d files)" % (d, n) for d, n in sorted(dirs.items()))
            q = q if len(q) <= QUIET_CHARS else q[:QUIET_CHARS] + " ..."
        lines.append("No match in %d candidate files%s: %s" % (
            len(quiet), "" if not tests else " (%d candidate tests)" % sum(len(by_file[f]) for f in quiet), q))

    paths = write_aux(arena, aux)
    cand_path = paths.get("candidates.txt")
    rel = {k: os.path.relpath(v, arena) for k, v in paths.items()}
    if "change.diff" in aux:
        diff_section = diff_section.replace("%(change.diff)s", rel.get("change.diff", "(not available)"))
    if cand_path:
        note = ("The full list of groups and candidate %s is in `%s`." % ("test ids" if tests else "files", rel["candidates.txt"]))
    else:  # nowhere to write: inline whatever the size
        lines, note = full, ""
    if pinned:
        pf = sorted({file_of(p) for p in pinned})
        pinned_section = ("\nAlways run, whatever you answer (test files the change modifies, or that read a changed data "
                          "file): %s\n" % (", ".join(pf[:40]) + (" ..." if len(pf) > 40 else "")))
    else:
        pinned_section = ""
    share = (res.get("time") or {}).get("share")
    with open(PROMPT_FILE, encoding="utf-8") as fh:
        tpl = string.Template(fh.read())
    prompt = tpl.substitute(
        change_where=where, diff_section=diff_section, n_cand=len(cands), unit_plural="tests" if tests else "test files",
        n_files=len(by_file), share_pct="%.0f" % (100 * share) if isinstance(share, (int, float)) else "?",
        groups="\n".join(glines), pinned_section=pinned_section, candidates="\n".join(lines),
        searched=(", ".join(names) + ("; removed text: " + " | ".join(repr(t[:40]) for t in strings) if strings else ""))
        or "(nothing could be extracted)", candidates_file_note=note, minutes=minutes,
        id_note=ID_NOTE if tests else "", list_rule=LIST_RULE_TESTS if tests else LIST_RULE_FILES)
    return prompt, cand_path, "\n".join(full)


def _compress_full(ids: list[str], f: str) -> list[str]:
    return _compress([i for i in ids if "::" in i], f, limit_params=False)


def write_aux(arena: str, files: dict[str, str]) -> dict[str, str]:
    """Write files for the model under the repository's git directory (not part of the working tree); they are
    deleted after the call."""
    try:
        gd = git(arena, "rev-parse", "--absolute-git-dir")
    except Exception:
        return {}
    if not os.path.realpath(gd).startswith(os.path.realpath(arena) + os.sep):
        return {}
    d = os.path.join(gd, "tia-prune")
    os.makedirs(d, exist_ok=True)
    out = {}
    for name, text in files.items():
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        out[name] = p
    return out


def write_candidates(arena: str, text: str) -> str | None:
    return write_aux(arena, {"candidates.txt": text}).get("candidates.txt")


# ------------------------------------------------------------------ answer

def extract_answer(text: str):
    """Last JSON object in the text that has a valid `verdict`."""
    dec = json.JSONDecoder()
    starts = [m.start() for m in re.finditer(r"\{", text or "")]
    for s in reversed(starts):
        try:
            obj, _ = dec.raw_decode(text, s)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("verdict") in ("prune", "keep_all", "none_affected"):
            return obj
    return None


def apply_answer(ans: dict, cands: list[str]) -> tuple[list[str] | None, list[str], str | None]:
    """Map the answer onto the candidates. Returns (kept candidates or None if unusable, notes, fallback reason)."""
    notes: list[str] = []
    if ans["verdict"] == "keep_all":
        return list(cands), notes, None
    if ans["verdict"] == "none_affected":
        # sentinel tests: a "no effect" verdict removes every candidate at once, so one wrong step in the model's
        # reasoning would lose all of them; the candidates it names as closest to the change still run
        closest = ans.get("closest")
        if not isinstance(closest, list) or not closest:
            return None, ["none_affected without closest candidates"], "none-without-closest"
        kept = set()
        by_file = {}
        for c in cands:
            by_file.setdefault(file_of(c), []).append(c)
        for e in closest:
            e = norm(str(e))
            f = file_of(e)
            if f in by_file:
                kept.update(by_file[f] if e == f else (_match(f, by_file[f], [e]) or by_file[f]))
            else:
                notes.append("closest entry is not a candidate: %s" % e)
        if not kept:
            return None, notes + ["no closest entry matched a candidate"], "none-without-closest"
        return sorted(kept), notes, None
    files = ans.get("files")
    others = ans.get("others", "keep")
    if not isinstance(files, dict) or others not in ("keep", "drop"):
        return None, ["malformed prune answer"], "unusable-answer"
    by_file: dict[str, list[str]] = {}
    for c in cands:
        by_file.setdefault(file_of(c), []).append(c)
    decided: dict[str, object] = {}
    for k, v in files.items():
        f = norm(str(k))
        if f not in by_file:
            notes.append("not a candidate file: %s" % k)
            continue
        decided[f] = v
    kept: list[str] = []
    for f, ids in by_file.items():
        v = decided.get(f, others)
        if v == "keep":
            kept.extend(ids)
        elif v == "drop":
            continue
        elif isinstance(v, list):
            sel = _match(f, ids, [str(x) for x in v])
            if not sel:
                notes.append("no candidate matched the list for %s -> kept whole" % f)
                sel = ids
            kept.extend(sel)
        else:
            notes.append("unknown decision for %s -> kept" % f)
            kept.extend(ids)
    if not kept and cands:
        return None, notes + ["prune verdict removed every candidate without saying none_affected"], "empty-prune"
    return sorted(set(kept)), notes, None


def _match(f: str, ids: list[str], wanted: list[str]) -> list[str]:
    out = set()
    for w in wanted:
        w = w.strip()
        if w == f or w == "":
            out.update(ids)
            continue
        full = w if w.startswith(f + "::") else f + "::" + w.lstrip(":")
        for i in ids:
            if i == full or i.startswith(full + "[") or i.startswith(full + "::") or ("::" not in i and i == f):
                out.add(i)
    return sorted(out)


# ------------------------------------------------------------------ model call

def default_cmd(model: str, budget: float) -> list[str]:
    # Read-only tools only (no shell: nothing can run tests, reach the network or write files); a short system
    # prompt instead of the coding-agent one; medium effort. Every turn re-reads the whole context, so the size
    # of the fixed part and the number of turns drive the cost.
    return ["claude", "-p", "--model", model, "--output-format", "stream-json", "--verbose",
            "--system-prompt", SYSTEM_PROMPT, "--effort", EFFORT,
            "--tools", "Read,Grep,Glob", "--allowedTools", "Read", "Grep", "Glob",
            "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
            "--max-budget-usd", "%.2f" % budget]


def tree_state(arena: str) -> str:
    h = hashlib.sha256()
    for args in (["status", "--porcelain", "--untracked-files=all"], ["diff", "--binary", "HEAD"]):
        h.update(subprocess.run(["git", *args], cwd=arena, capture_output=True).stdout)
    return h.hexdigest()


def audit(events: list[dict], arena: str) -> dict:
    ran, net, outside, n = [], [], [], 0
    for ev in events:
        if ev.get("type") != "assistant":
            continue
        for b in ev.get("message", {}).get("content", []) or []:
            if b.get("type") != "tool_use":
                continue
            n += 1
            inp = b.get("input", {}) or {}
            if b.get("name") == "Bash":
                cmd = inp.get("command", "")
                if any(re.search(p, cmd) for p in TEST_RUN_PATTERNS):
                    ran.append(cmd[:300])
                if any(re.search(p, cmd) for p in NETWORK_PATTERNS):
                    net.append(cmd[:300])
                for tok in re.findall(r"""(?:^|(?<=[\s"'=>]))/[\w./-]+""", cmd):
                    if not tok.startswith(arena) and not tok.startswith(("/dev/null", "/usr/bin/", "/bin/")):
                        outside.append("Bash path outside checkout: %s" % tok[:200])
                        break
            for key in ("file_path", "path"):
                v = inp.get(key)
                if isinstance(v, str) and v.startswith("/") and not v.startswith(arena):
                    outside.append("%s outside checkout: %s" % (b.get("name"), v))
    return {"n_tool_calls": n, "possible_test_execution": ran, "possible_network": net, "possible_outside": outside}


def call_model(prompt: str, arena: str, model: str, model_cmd: str | None, timeout: float, budget: float,
               transcript: str | None) -> dict:
    """Run the model command with the prompt on stdin. Returns text/cost/usage/events/timing."""
    if model_cmd:
        cmd = ["bash", "-c", model_cmd]
    else:
        cmd = default_cmd(model, budget)
    env = dict(os.environ)
    env.pop("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD", None)
    env.update(TIA_MODEL=model, TIA_MAX_USD="%.2f" % budget)
    if not model_cmd:
        # a pruning call lasts minutes, not hours: 5-minute cache writes cost 1.25x input instead of 2x
        env.setdefault("CLAUDE_CODE_PROMPT_CACHE_TTL", "5m")
    pf = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
    pf.write(prompt)
    pf.close()
    env["TIA_PROMPT_FILE"] = pf.name
    out_fh = tempfile.TemporaryFile("w+")
    t0, timed_out, stderr = time.monotonic(), False, ""
    try:
        with open(pf.name) as stdin:
            p = subprocess.Popen(cmd, cwd=arena, stdin=stdin, stdout=out_fh, stderr=subprocess.PIPE, text=True,
                                 env=env, start_new_session=True)
            _CHILDREN.add(p.pid)
            try:
                _, stderr = p.communicate(timeout=max(5.0, timeout))
            except subprocess.TimeoutExpired:
                timed_out = True
                os.killpg(p.pid, signal.SIGKILL)
                _, stderr = p.communicate()
            finally:
                _CHILDREN.discard(p.pid)
        rc = p.returncode
    except OSError as ex:
        return {"ok": False, "error": "cannot start model command: %s" % ex, "seconds": 0.0, "events": [],
                "cost_usd": None, "text": ""}
    finally:
        os.unlink(pf.name)
    wall = time.monotonic() - t0
    out_fh.seek(0)
    raw = out_fh.read()
    out_fh.close()
    events, plain = [], []
    for line in raw.splitlines():
        try:
            e = json.loads(line)
            if isinstance(e, dict) and "type" in e:
                events.append(e)
                continue
        except ValueError:
            pass
        plain.append(line)
    kept = [e for e in events if e.get("type") in ("assistant", "user", "result")
            or (e.get("type") == "system" and e.get("subtype") == "init")]
    if transcript:
        os.makedirs(os.path.dirname(os.path.abspath(transcript)), exist_ok=True)
        with open(transcript, "w", encoding="utf-8") as fh:
            if kept:
                fh.write("".join(json.dumps(e) + "\n" for e in kept))
            else:
                fh.write(raw)
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if result is not None:
        text = result.get("result") or ""
        answer = extract_answer(text)
        if answer is None:
            for ev in reversed(events):
                if ev.get("type") == "assistant":
                    t = "".join(b.get("text", "") for b in ev.get("message", {}).get("content", []) or []
                                if b.get("type") == "text")
                    answer = extract_answer(t)
                    if answer is not None:
                        break
        usage = result.get("usage", {}) or {}
        cost = result.get("total_cost_usd")
        tokens = {k: usage.get(k) for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                                            "cache_read_input_tokens")}
        turns, is_error = result.get("num_turns"), result.get("is_error")
    else:
        text = "\n".join(plain)
        answer = extract_answer(text)
        cost, tokens, turns, is_error = None, None, None, None
    return {"ok": rc == 0 and not timed_out, "rc": rc, "timed_out": timed_out, "seconds": round(wall, 1),
            "cost_usd": cost, "tokens": tokens, "num_turns": turns, "is_error": is_error, "answer": answer,
            "events": events, "stderr": (stderr or "")[-500:], "text": text[-2000:]}


# ------------------------------------------------------------------ policy

def needs_model(res: dict) -> bool:
    """True when the frozen policy calls the model for this engine result."""
    if res.get("status") != "ok" or res.get("run_all"):
        return False
    share = (res.get("time") or {}).get("share")
    if isinstance(share, (int, float)) and share <= SHARE_THRESHOLD:
        return False
    return bool(pinned_and_candidates(res)[1])


def prune(res: dict, arena: str, model: str = DEFAULT_MODEL, model_cmd: str | None = None,
          durations: dict | None = None, elapsed: float = 0.0, max_seconds: float = MAX_SECONDS,
          max_usd: float = MAX_USD, transcript: str | None = None, minutes: int = MINUTES_HINT) -> dict:
    """Apply the frozen policy to a unified engine result; returns a new result with `pruning`."""
    out = dict(res)
    out["selected_before_prune"] = list(res.get("selected") or [])
    info = {"called": False, "model": model, "threshold_share": SHARE_THRESHOLD, "candidates": 0, "pinned": 0,
            "kept": None, "dropped": 0, "seconds": 0.0, "cost_usd": 0.0, "fallback": None, "reason": None}
    out["pruning"] = info
    if res.get("status") != "ok":
        info["reason"] = "engine-error"
        return out
    if res.get("run_all"):
        info["reason"] = "run-all"
        return out
    share = (res.get("time") or {}).get("share")
    info["share"] = share
    if isinstance(share, (int, float)) and share <= SHARE_THRESHOLD:
        info["reason"] = "selection-small"
        return out
    pins = pin_reasons(res)
    pinned, cands = pinned_and_candidates(res)
    by: dict[str, int] = {}
    for r_ in pins.values():
        by[r_] = by.get(r_, 0) + 1
    info.update(candidates=len(cands), pinned=len(pinned), pinned_by=by, kept=len(cands))
    if not cands:
        info["reason"] = "no-candidates"
        return out
    if share is None:
        info["share_note"] = "time share unknown (no durations): model called"
    info["reason"] = "selection-large"
    remaining = max_seconds - elapsed - 15.0
    if remaining < 30:
        info["fallback"] = "no-time-left"
        return out
    budget = min(MODEL_BUDGET_USD, max_usd - 0.5) if max_usd >= 1.0 else max_usd
    prompt, cand_path, _ = render(res, pinned, cands, arena, durations, minutes)
    info["prompt_chars"] = len(prompt)
    info["prompt_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()[:16]
    before = tree_state(arena)
    info["called"] = True
    r = call_model(prompt, arena, model, model_cmd, remaining, budget, transcript)
    if cand_path:
        import shutil
        shutil.rmtree(os.path.dirname(cand_path), ignore_errors=True)
    after = tree_state(arena)
    info.update(seconds=r.get("seconds", 0.0), cost_usd=r.get("cost_usd"), tokens=r.get("tokens"),
                num_turns=r.get("num_turns"), timed_out=r.get("timed_out"))
    info["audit"] = {**audit(r.get("events") or [], arena), "tree_modified_by_model": before != after}
    fb = None
    if r.get("timed_out"):
        fb = "timeout"
    elif r.get("error"):
        fb = "model-command-failed"
    elif r.get("cost_usd") is not None and r["cost_usd"] > max_usd:
        fb = "over-budget"
    elif before != after:
        fb = "checkout-modified"
    elif r.get("answer") is None:
        fb = "unusable-answer"
    if fb:
        info["fallback"] = fb
        info["model_tail"] = (r.get("text") or r.get("stderr") or "")[-300:]
        return out
    ans = r["answer"]
    info["verdict"] = ans.get("verdict")
    kept, notes, fb = apply_answer(ans, cands)
    if notes:
        info["notes"] = notes[:50]
    if kept is None:
        info["fallback"] = fb
        return out
    final = sorted(set(pinned) | set(kept))
    info.update(kept=len(kept), dropped=len(cands) - len(kept))
    out["selected"] = final
    if durations:
        sel, total = share_of(final, durations, res.get("granularity") == "tests")
        info["share_after"] = round(sel / total, 4) if total else None
    return out
