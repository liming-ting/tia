"""Compiled sources (Cython, C/C++, Fortran, Rust, ...) inside the repository: which extension modules a changed file
can end up in, and whether a Cython change touches only function bodies.

The tool never builds anything. A changed compiled source reaches a test only through the extension module(s) the
build makes from it, after the build. The recording knows which extension modules of the repository's packages were
loaded (and by whom); the static picture knows which Python code imports their names. See README "Compiled sources"
for the policy and DEV_NOTES "Phase 3" for the safety argument.
"""
import posixpath
import re

CYTHON = (".pyx", ".pxd", ".pxi")
NATIVE = (".c", ".cc", ".cpp", ".cxx", ".c++", ".h", ".hh", ".hpp", ".hxx", ".h++", ".inl",
          ".f", ".for", ".f77", ".f90", ".f95", ".f03", ".f08", ".rs", ".cu", ".cuh", ".swg")
TEMPLATE = (".tp", ".in", ".src", ".templ", ".template")
# files whose text decides which sources go into which extension module (their own change is build configuration)
BUILD_FILES = ("meson.build", "meson.options", "meson_options.txt", "CMakeLists.txt", "setup.py", "Cargo.toml",
               "build.rs", "SConstruct", "SConscript", "Makefile", "makefile", "GNUmakefile", "wscript", "BUILD",
               "BUILD.bazel", "Setup", "pyproject.toml", "setup.cfg")
BENIGN_INIT_CALLS = re.compile(r"\b(?:\w+\.)?import_array\s*\(\s*\)|\b(?:\w+\.)?import_umath\s*\(\s*\)|"
                               r"\b(?:\w+\.)?import_ufunc\s*\(\s*\)")


def effective_ext(path):
    """Extension of a compiled source, looking through template suffixes ("x.pyx.tp" -> ".pyx"); None if the file
    is not a compiled source."""
    base = posixpath.basename(path)
    low = base.lower()
    for t in TEMPLATE:
        if low.endswith(t) and low.count(".") >= 2:
            low = low[:-len(t)]
            break
    for e in CYTHON:
        if low.endswith(e):
            return e
    for e in NATIVE:
        if low.endswith(e):
            return e
    return None


def is_compiled(path):
    return effective_ext(path) is not None


def generated_name(path):
    """Path with template suffixes removed ("a/_x.pyx.tp" -> "a/_x.pyx")."""
    low = path.lower()
    for t in TEMPLATE:
        if low.endswith(t) and posixpath.basename(low).count(".") >= 2:
            return path[:-len(t)]
    return path


def stem(path):
    b = posixpath.basename(generated_name(path))
    return b.split(".", 1)[0]


# ------------------------------------------------------------------------------------------------ Cython structure
_STR_PREFIX = re.compile(r"""(?i)(?:[rbuf]{0,2})("{3}|'{3}|"|')""")


def _logical_lines(text):
    """Cython/Python source -> [(indent, text without comments, is_string_only)], joining bracket continuations and
    backslash continuations; triple-quoted strings are kept inside their line. Compiler-directive comments
    (`# cython: ...`, `# distutils: ...`) are kept as lines of their own because they change the build."""
    out = []
    lines = text.split("\n")
    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i]
        st = raw.strip()
        if not st:
            i += 1
            continue
        if st.startswith("#"):
            low = st[1:].strip().lower()
            if low.startswith("cython:") or low.startswith("distutils:"):
                out.append((0, st, False))
            i += 1
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        buf = []
        depth = 0
        quote = None
        j = i
        while j < n:
            line = lines[j]
            k = 0
            seg = []
            L = len(line)
            while k < L:
                c = line[k]
                if quote:
                    if line.startswith(quote, k) and (len(quote) == 3 or line[k - 1:k] != "\\"):
                        seg.append(quote)
                        k += len(quote)
                        quote = None
                        continue
                    if c == "\\" and k + 1 < L:
                        seg.append(line[k:k + 2])
                        k += 2
                        continue
                    seg.append(c)
                    k += 1
                    continue
                if c == "#":
                    break
                if c in "\"'":
                    q = line[k:k + 3] if line[k:k + 3] in ('"""', "'''") else c
                    quote = q
                    seg.append(q)
                    k += len(q)
                    continue
                if c in "([{":
                    depth += 1
                elif c in ")]}":
                    depth = max(0, depth - 1)
                seg.append(c)
                k += 1
            s = "".join(seg).rstrip()
            j += 1
            if quote is not None:
                buf.append(s + "\n")
                if quote in ('"', "'"):
                    quote = None      # unterminated single-quoted string: give up on this line
                continue
            if s.endswith("\\"):
                buf.append(s[:-1].strip() + " ")
                continue
            buf.append(s.strip() if buf else s.strip())
            if depth > 0:
                buf.append(" ")
                continue
            break
        txt = "".join(buf).strip()
        if txt:
            out.append((indent, txt, bool(_STR_PREFIX.match(txt)) and _only_string(txt)))
        i = j
    return out


def _only_string(txt):
    m = _STR_PREFIX.match(txt)
    if not m:
        return False
    q = m.group(1)
    rest = txt[m.end():]
    end = rest.find(q)
    return end >= 0 and not rest[end + len(q):].strip()


_DEF = re.compile(r"^(?:async\s+)?(?:def|cpdef|cdef)\b")
_CLASSY = re.compile(r"^(?:cdef\s+(?:public\s+|api\s+|packed\s+|readonly\s+)*(?:class|struct|union|enum|extern|cppclass)\b"
                     r"|ctypedef\b|class\b|cdef\s*:)")
_DECL_BLOCK = re.compile(r"^(?:cdef\s+extern\b|ctypedef\b|cdef\s+(?:public\s+|api\s+|packed\s+)*(?:struct|union|enum|"
                         r"cppclass)\b|cdef\s*:|cdef\s+(?:public|api|readonly)\s*:)")
_CALLEE = re.compile(r"([A-Za-z_]\w*)\s*\(")


def _is_function_header(txt):
    """A def/cpdef/cdef line that opens a function block (not a declaration, class, struct or extern block)."""
    if not _DEF.match(txt) or _CLASSY.match(txt) or not txt.endswith(":") or "(" not in txt:
        return False
    return "=" not in txt[:txt.index("(")]


def _func_name(txt):
    head = txt[:txt.index("(")].strip()
    return re.split(r"[\s*&]+", head)[-1]


_IDENT = re.compile(r"\b[A-Za-z_]\w*\b")


def _strip_strings(t):
    return re.sub(r"(?s)(\"\"\".*?\"\"\"|'''.*?'''|\"(?:\\.|[^\"])*\"|'(?:\\.|[^'])*')", "''", t)


def structure(text):
    """Cython/Python module -> {"module": [lines run or declared at module level, in order, with class bodies],
    "funcs": {(qualname, occurrence): {"head": header text, "doc": docstring text, "body": [lines]}},
    "local": names of functions and classes defined in the file, "cimported": names brought in by cimport,
    "init_callees": names called by code that runs when the module initialises (module level and class bodies,
    C declarations excluded)}."""
    lines = _logical_lines(text)
    module, funcs, counts = [], {}, {}
    local, cimported, callees, mentions = set(), set(), set(), set()
    stack = []   # [(indent, kind, key)]  kind: "class" | "func" | "decl"
    pending_decos = []
    decorated = set()
    for indent, txt, is_str in lines:
        while stack and indent <= stack[-1][0]:
            stack.pop()
        in_func = next((x for x in reversed(stack) if x[1] == "func"), None)
        if in_func is not None:
            f = funcs[in_func[2]]
            if is_str and not f["body"] and not f["doc"] and in_func is stack[-1]:
                f["doc"] = txt
            else:
                f["body"].append("%d|%s" % (indent - in_func[0], txt))
            continue
        in_decl = any(x[1] == "decl" for x in stack)
        if txt.startswith("@") and not in_decl:
            pending_decos.append(txt)
            continue
        if not in_decl and _is_function_header(txt):
            q = [x[2] for x in stack if x[1] == "class"]
            name = _func_name(txt)
            local.add(name)
            qn = ".".join(q + [name])
            k = counts.get(qn, 0)
            counts[qn] = k + 1
            key = (qn, k)
            funcs[key] = {"head": "\n".join(pending_decos + [txt]), "doc": "", "body": []}
            for d in pending_decos:
                callees.update(_CALLEE.findall(_strip_strings(d)))
                callees.add(re.sub(r"[^\w.].*", "", d[1:]).split(".")[0])
                mentions.update(_IDENT.findall(_strip_strings(d)))
            if pending_decos:
                decorated.add(qn)
            pending_decos = []
            stack.append((indent, "func", key))
            continue
        decos, pending_decos = pending_decos, []
        module.append("%d|%s" % (len(stack), "\n".join(decos + [txt])))
        for d in decos:
            callees.update(_CALLEE.findall(_strip_strings(d)))
            mentions.update(_IDENT.findall(_strip_strings(d)))
        if in_decl:
            continue
        m = re.match(r"^(?:cdef\s+(?:public\s+|api\s+)*class|class)\s+(\w+)", txt)
        if m and txt.endswith(":"):
            local.add(m.group(1))
            stack.append((indent, "class", m.group(1)))
            continue
        if _DECL_BLOCK.match(txt) and txt.endswith(":"):
            stack.append((indent, "decl", None))
            continue
        cm = re.match(r"^from\s+\S+\s+cimport\s+(.+)$", txt)
        if cm:
            for nm in re.split(r"[,()\s]+", cm.group(1)):
                if re.match(r"^\w+$", nm or "") and nm != "as":
                    cimported.add(nm)
            continue
        if _executable(txt):
            t = BENIGN_INIT_CALLS.sub("", _strip_strings(txt))
            callees.update(_CALLEE.findall(t))
            mentions.update(_IDENT.findall(t))
    return {"module": module, "funcs": funcs, "local": local, "cimported": cimported, "init_callees": callees,
            "init_mentions": mentions, "decorated": decorated}


def _executable(txt):
    """Is a module-level (or class-level) line code that runs when the module initialises (not an import or a C
    declaration without initialiser)?"""
    if re.match(r"^(?:from\s+\S+\s+)?c?import\b|^include\b|^DEF\b|^IF\b|^ELIF\b|^ELSE\b|^ctypedef\b|^#", txt):
        return False
    if re.match(r"^cdef\b", txt) and "=" not in _strip_strings(txt):
        return False
    return True


def init_calls(st, names):
    """Does module initialisation (module level, class bodies, decorators) call one of `names`?"""
    # any mention counts, not only calls: `register("f", f)` hands a local function to other code (review R4)
    return bool((st["init_callees"] | st.get("init_mentions", set())) & set(names))


def diff(old_text, new_text):
    """Compare two versions of a Cython file. Returns {"noop": bool, "module_same": bool, "funcs": [qualnames whose
    header or body changed, appeared or disappeared], "docs": [qualnames whose docstring changed],
    "init_calls_local": bool}. module_same is False when anything outside function definitions changed: module-level
    lines (imports, cimports, C declarations, globals, compiler directives) or class bodies (attribute layout).
    init_calls_local: module initialisation calls a function or class of this file (which may run changed code).
    Comments and blank lines never count; `# cython:` / `# distutils:` directive comments do."""
    a, b = structure(old_text), structure(new_text)
    res = {"noop": False, "module_same": False, "funcs": [], "docs": [],
           "init_calls_local": init_calls(a, a["local"]) or init_calls(b, b["local"])}
    if a["module"] == b["module"] and a["funcs"] == b["funcs"]:
        res["noop"] = True
        return res
    res["module_same"] = a["module"] == b["module"]
    for k in sorted(set(a["funcs"]) | set(b["funcs"])):
        fa, fb = a["funcs"].get(k), b["funcs"].get(k)
        if fa is None or fb is None or fa["head"] != fb["head"] or fa["body"] != fb["body"]:
            res["funcs"].append(k[0])
            if k[0] in a["decorated"] or k[0] in b["decorated"]:
                res["init_calls_local"] = True   # a decorator may keep the function elsewhere (review R4)
        if fa is not None and fb is not None and fa["doc"] != fb["doc"]:
            res["docs"].append(k[0])
    return res


# ------------------------------------------------------------------------------------------------ dependencies
_CIMPORT_FROM = re.compile(r"^\s*from\s+([.\w]+)\s+cimport\s+(.+)$", re.M)
_CIMPORT = re.compile(r"^\s*cimport\s+(.+)$", re.M)
_PYIMPORT_FROM = re.compile(r"^\s*from\s+([.\w]+)\s+import\b", re.M)
_INCLUDE = re.compile(r"""^\s*include\s+["']([^"']+)["']""", re.M)
_EXTERN = re.compile(r"""cdef\s+extern\s+from\s+["']([^"']+)["']""")
_CINCLUDE = re.compile(r"""^\s*#\s*include\s*[<"]([^>"]+)[>"]""", re.M)
_RS_MOD = re.compile(r"^\s*(?:pub\s+)?mod\s+(\w+)\s*;", re.M)
_F_INCLUDE = re.compile(r"""^\s*(?:include|INCLUDE)\s+["']([^"']+)["']""", re.M)
_F_USE = re.compile(r"^\s*use\s+(\w+)", re.M | re.I)


def _resolve_rel(mod_of_file, is_pkg, dotted):
    if not dotted.startswith("."):
        return dotted
    level = len(dotted) - len(dotted.lstrip("."))
    rest = dotted[level:]
    parts = mod_of_file.split(".")
    if not is_pkg:
        parts = parts[:-1]
    if level > 1:
        parts = parts[:len(parts) - (level - 1)]
    base = ".".join(parts)
    return (base + "." + rest if rest else base) if base else rest


def references(path, text, modname):
    """What a compiled source refers to: ("mod", dotted module) for cimports, ("file", basename) for includes and
    extern headers, ("rsmod", name) for Rust `mod x;`."""
    out = set()
    ext = effective_ext(path)
    if ext in CYTHON:
        # Python-level imports inside compiled code count too: another extension module's Python-visible
        # functions called from here change what this module does
        for m in _PYIMPORT_FROM.finditer(text):
            out.add(("mod", _resolve_rel(modname, False, m.group(1))))
        for m in _CIMPORT_FROM.finditer(text):
            base = _resolve_rel(modname, False, m.group(1))
            out.add(("mod", base))
            for nm in re.split(r"[,()\s]+", m.group(2)):
                nm = nm.strip()
                if nm and nm != "as" and re.match(r"^\w+$", nm):
                    out.add(("mod", base + "." + nm))      # `from pkg cimport submodule`
        for m in _CIMPORT.finditer(text):
            for nm in m.group(1).split(","):
                nm = nm.strip().split(" as ")[0].strip()
                if nm:
                    out.add(("mod", _resolve_rel(modname, False, nm)))
        for m in _INCLUDE.finditer(text):
            out.add(("file", posixpath.basename(m.group(1))))
        for m in _EXTERN.finditer(text):
            out.add(("file", posixpath.basename(m.group(1))))
    for m in _CINCLUDE.finditer(text):
        out.add(("file", posixpath.basename(m.group(1))))
    if ext == ".rs":
        for m in _RS_MOD.finditer(text):
            out.add(("rsmod", m.group(1)))
    if ext in (".f", ".for", ".f77", ".f90", ".f95", ".f03", ".f08"):
        for m in _F_INCLUDE.finditer(text):
            out.add(("file", posixpath.basename(m.group(1))))
        for m in _F_USE.finditer(text):
            out.add(("fmod", m.group(1).lower()))
    return out
