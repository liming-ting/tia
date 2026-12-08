"""Static picture of Python modules (stdlib only).

``summarize`` produces, for one module, everything the safety net needs about *who uses which name*:
  - function blocks (``qualname@firstline``; firstline = first decorator line = ``co_firstlineno``),
  - names bound at load level, ``__all__``, star imports,
  - per load-level statement: names it binds, objects it mutates, in-repository callables it calls,
  - per site (a function block or a load-level statement ``#i``): the (module, name) pairs it reads,
    resolved through import aliases and module attribute chains; ``*`` means "any name of that module",
  - per function block: module-level objects it mutates and in-repository callables it references,
  - dynamic imports (``importlib.import_module``/``__import__``) with constant names or constant prefixes.

``diff_module`` compares two versions of a module on the AST (comments/formatting never count) and returns the
changed function bodies, changed function headers and changed load-level statements with the names they bind.
"""
import ast
import builtins
import copy
import difflib
import warnings

BUILTINS = frozenset(dir(builtins))
# the only ways Python code reads a docstring: the __doc__ attribute and library helpers built on it
DOC_READERS = frozenset({"__doc__", "getdoc", "pydoc", "doctest", "getcomments"})

# external callables known to change interpreter-wide state when called at load time
GLOBAL_STATE_CALLS = {
    "warnings.filterwarnings", "warnings.simplefilter", "warnings.resetwarnings",
    "logging.basicConfig", "logging.disable", "logging.captureWarnings", "logging.setLoggerClass",
    "logging.config.dictConfig", "logging.config.fileConfig",
    "sys.setrecursionlimit", "sys.setswitchinterval", "sys.settrace", "sys.setprofile", "sys.set_int_max_str_digits",
    "os.chdir", "os.putenv", "os.unsetenv", "os.umask", "locale.setlocale", "signal.signal", "atexit.register",
    "random.seed", "socket.setdefaulttimeout", "threading.settrace", "threading.setprofile", "gc.disable",
    "gc.enable", "gc.set_threshold", "faulthandler.enable", "decimal.setcontext", "asyncio.set_event_loop_policy",
    "asyncio.set_event_loop", "copyreg.pickle", "mimetypes.add_type", "mimetypes.init", "codecs.register",
    "numpy.random.seed", "numpy.seterr", "numpy.set_printoptions", "matplotlib.use", "sys.path.insert",
    "sys.path.append", "sys.path.extend", "sys.meta_path.insert", "sys.meta_path.append", "os.environ.update",
    "os.environ.setdefault", "os.environ.pop", "builtins.setattr",
}

FUNC = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
COMPS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def parse(src, filename="<unknown>"):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(src, filename=filename)
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return None


def docstring_node(body):
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        return body[0]
    return None


def first_line(node):
    decs = getattr(node, "decorator_list", None)
    if decs:
        return min([node.lineno] + [d.lineno for d in decs])
    return node.lineno


def resolve_relative(modname, is_pkg, level, module):
    if not level:
        return module or ""
    parts = modname.split(".") if modname else []
    if not is_pkg:
        parts = parts[:-1]
    if level > 1:
        parts = parts[:len(parts) - (level - 1)] if level - 1 <= len(parts) else []
    base = ".".join(parts)
    if module:
        return base + "." + module if base else module
    return base


def target_names(t, out):
    """Names bound by an assignment target (Name) and bases of Attribute/Subscript targets (returned separately)."""
    if isinstance(t, ast.Name):
        out.append(t.id)
    elif isinstance(t, (ast.Tuple, ast.List)):
        for e in t.elts:
            target_names(e, out)
    elif isinstance(t, ast.Starred):
        target_names(t.value, out)


def bound_names(stmt):
    """Names a statement binds in the scope it runs in (not inside nested function/class bodies)."""
    out = []

    def visit(n):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.append(n.name)
            for d in n.decorator_list:
                visit(d)
            if not isinstance(n, ast.ClassDef):
                for d in n.args.defaults + [x for x in n.args.kw_defaults if x is not None]:
                    visit(d)
            return
        if isinstance(n, ast.Lambda):
            return
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                if a.name == "*":
                    out.append("*")
                elif a.asname:
                    out.append(a.asname)
                else:
                    out.append(a.name.split(".")[0])
            return
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            out.append(n.id)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            out.append(n.name)
        elif isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
            out.append(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            out.append(n.rest)
        elif isinstance(n, COMPS):
            # comprehension targets are local to the comprehension; walrus inside binds outside
            for g in n.generators:
                for x in ast.walk(g.iter):
                    if isinstance(x, ast.NamedExpr):
                        target_names(x.target, out)
            for x in ast.walk(n):
                if isinstance(x, ast.NamedExpr):
                    target_names(x.target, out)
            return
        for c in ast.iter_child_nodes(n):
            visit(c)

    visit(stmt)
    return out


class Env:
    """Module-level name environment: import aliases."""

    def __init__(self, modname, is_pkg, known):
        self.modname = modname
        self.is_pkg = is_pkg
        self.known = known          # set of in-repository module names
        self.alias = {}             # name -> list of ("mod", M) | ("attr", M, n)
        self.stars = []             # target modules of `from M import *`

    def is_known(self, m):
        return m in self.known

    def add_import(self, stmt, table):
        if isinstance(stmt, ast.Import):
            for a in stmt.names:
                if a.asname:
                    table.setdefault(a.asname, []).append(("mod", a.name))
                else:
                    top = a.name.split(".")[0]
                    table.setdefault(top, []).append(("mod", top))
        elif isinstance(stmt, ast.ImportFrom):
            base = resolve_relative(self.modname, self.is_pkg, stmt.level, stmt.module)
            for a in stmt.names:
                if a.name == "*":
                    if table is self.alias:
                        self.stars.append(base)
                    continue
                nm = a.asname or a.name
                sub = base + "." + a.name if base else a.name
                if sub in self.known:
                    table.setdefault(nm, []).append(("mod", sub))
                    table[nm].append(("attr", base, a.name))
                else:
                    table.setdefault(nm, []).append(("attr", base, a.name))


class Analyzer:
    """Collects uses / mutations / callees per site for one module."""

    def __init__(self, tree, modname, is_pkg, known):
        self.tree = tree
        self.modname = modname
        self.env = Env(modname, is_pkg, known)
        self.known = known
        self.uses = {}        # site -> set of (mod, name)
        self.muts = {}        # site -> set of (mod, name)
        self.calls = {}       # site -> set of (mod, name) (in-repository callees)
        self.ext = set()      # sites with interpreter-global side effects
        self.dynimp = {}      # site -> set of ("const", m) | ("prefix", p) | ("any", "")
        self.imps = {}        # site -> set of in-repository modules imported (import statements)
        self.blocks = []      # [qualname, firstline, defline, endline]
        self.classes = []     # [qualname, firstline, endline]
        self.stmts = []       # per top-level statement: dict
        self.dynbind = False
        self.docsites = set()   # sites that can read docstrings (__doc__, inspect.getdoc, pydoc, doctest)

    # -------------------------------------------------------------- entry
    def run(self):
        body = self.tree.body
        # pass 1: module-level import aliases (anywhere at load level, incl. inside if/try)
        for st in body:
            for n in self._load_level_nodes(st):
                if isinstance(n, (ast.Import, ast.ImportFrom)):
                    self.env.add_import(n, self.env.alias)
        self.module_binds = set()
        for st in body:
            self.module_binds.update(bound_names(st))
        for i, st in enumerate(body):
            site = "#%d" % i
            self.cur_site = site
            self._visit_load(st, site, cls_stack=[], qual=[])
            b = bound_names(st)
            ent = {"binds": sorted(set(b)), "lines": [st.lineno, getattr(st, "end_lineno", st.lineno)]}
            if isinstance(st, ast.ImportFrom):
                # `from m import a, b as c` binds each local name to one attribute of m, independently
                base = resolve_relative(self.modname, self.env.is_pkg, st.level, st.module)
                ent["from"] = [[a.asname or a.name, base, a.name] for a in st.names]
            self.stmts.append(ent)
        return self

    def _load_level_nodes(self, st):
        """Nodes executed at load level (do not descend into function bodies/lambdas)."""
        stack = [st]
        while stack:
            n = stack.pop()
            yield n
            if isinstance(n, FUNC):
                stack.extend(n.decorator_list)
                stack.extend(n.args.defaults)
                stack.extend(x for x in n.args.kw_defaults if x is not None)
                continue
            if isinstance(n, ast.Lambda):
                continue
            stack.extend(ast.iter_child_nodes(n))

    # -------------------------------------------------------------- recording helpers
    def _add(self, d, site, item):
        s = d.get(site)
        if s is None:
            s = d[site] = set()
        s.add(item)

    def _resolve_name(self, name, local_aliases):
        """Targets of a global name: list of ("mod", M) | ("attr", M, n)."""
        if local_aliases is not None:
            for tbl in reversed(local_aliases):
                if name in tbl:
                    return tbl[name]
        t = self.env.alias.get(name)
        if t:
            # the import alias is itself a binding of this module: a changed import line must reach its readers
            return list(t) + [("self", self.modname, name)]
        if name not in self.module_binds and not self.env.stars and name in BUILTINS:
            return []
        res = [("attr", self.modname, name)]
        if name not in self.module_binds:
            for s in self.env.stars:
                res.append(("attr", s, name))
        return res

    def _chain(self, node):
        """Attribute chain a.b.c -> ("a", ["b", "c"]) or None."""
        attrs = []
        while isinstance(node, ast.Attribute):
            attrs.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            return node.id, list(reversed(attrs))
        return None

    def _walk_chain(self, targets, attrs):
        """Resolve module alias targets along an attribute chain. Returns list of (mod, name) uses and the final
        object reference: ("mod", M) if the chain ends on a module, ("attr", M, n) if it ends on a name of M, or
        ("ext", dotted) for things outside the repository."""
        uses = []
        finals = []
        for t in targets:
            if t[0] == "self":
                uses.append((t[1], t[2]))
                continue
            if t[0] == "attr" and (t[1] + "." + t[2]) in self.known:
                continue  # `from pkg import submodule`: the ("mod", ...) target covers it
            if t[0] == "attr":
                m, n = t[1], t[2]
                if m in self.known or m == self.modname:
                    uses.append((m, n))
                finals.append(("attr", m, n) if not attrs else ("obj", m, n))
                if m not in self.known and m != self.modname:
                    finals[-1] = ("ext", (m + "." + n) + ("." + ".".join(attrs) if attrs else ""))
                continue
            m = t[1]
            i = 0
            cur = m
            while i < len(attrs) and (cur + "." + attrs[i]) in self.known:
                uses.append((cur, attrs[i]))
                cur = cur + "." + attrs[i]
                i += 1
            if cur in self.known:
                if i < len(attrs):
                    uses.append((cur, attrs[i]))
                    finals.append(("attr", cur, attrs[i]) if i == len(attrs) - 1 else ("obj", cur, attrs[i]))
                else:
                    finals.append(("mod", cur))
            else:
                finals.append(("ext", ".".join([cur] + attrs[i:])))
        return uses, finals

    # -------------------------------------------------------------- generic expression visitor
    def _visit_expr(self, node, site, local, aliases, cls_name):
        """Visit an expression/statement subtree in a scope. `local`: set of names local to the current function
        scope (None at load level). `aliases`: stack of function-level import tables."""
        stack = [node]
        while stack:
            n = stack.pop()
            if local is not None and "doctest_namespace" in local and self._doctest_ns(n, site, local, aliases,
                                                                                         cls_name):
                continue
            if isinstance(n, FUNC):
                # header evaluated here; body is its own block
                stack.extend(n.decorator_list)
                stack.extend(n.args.defaults)
                stack.extend(x for x in n.args.kw_defaults if x is not None)
                for a in n.args.posonlyargs + n.args.args + n.args.kwonlyargs:
                    if a.annotation is not None:
                        stack.append(a.annotation)
                for a in (n.args.vararg, n.args.kwarg):
                    if a is not None and a.annotation is not None:
                        stack.append(a.annotation)
                if n.returns is not None:
                    stack.append(n.returns)
                continue
            if isinstance(n, ast.ClassDef):
                stack.extend(n.decorator_list)
                stack.extend(n.bases)
                stack.extend(k.value for k in n.keywords)
                continue
            if isinstance(n, ast.Lambda):
                lam_local = set(local or ()) | {a.arg for a in n.args.posonlyargs + n.args.args + n.args.kwonlyargs}
                for a in (n.args.vararg, n.args.kwarg):
                    if a is not None:
                        lam_local.add(a.arg)
                stack.extend(n.args.defaults)
                stack.extend(x for x in n.args.kw_defaults if x is not None)
                self._visit_expr(n.body, site, lam_local, aliases, cls_name)
                continue
            if isinstance(n, COMPS):
                comp_local = set(local or ())
                for g in n.generators:
                    tn = []
                    target_names(g.target, tn)
                    comp_local.update(tn)
                self._visit_expr(n.generators[0].iter, site, local, aliases, cls_name)
                for g in n.generators:
                    for x in [g.iter] if g is not n.generators[0] else []:
                        self._visit_expr(x, site, comp_local, aliases, cls_name)
                    for c in g.ifs:
                        self._visit_expr(c, site, comp_local, aliases, cls_name)
                for part in ([n.key, n.value] if isinstance(n, ast.DictComp) else [n.elt]):
                    self._visit_expr(part, site, comp_local, aliases, cls_name)
                continue
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                self._record_import(n, site, aliases)
                continue
            if isinstance(n, ast.Call):
                self._record_call(n, site, local, aliases, cls_name)
            if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
                tgts = n.targets if isinstance(n, (ast.Assign, ast.Delete)) else [n.target]
                for t in tgts:
                    self._record_store(t, site, local, aliases, cls_name)
                if isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Attribute) and n.target.attr == "__doc__":
                    self.docsites.add(site)   # `f.__doc__ += ...` reads the docstring too
            if isinstance(n, ast.Global) and local is not None:
                for nm in n.names:
                    self._add(self.muts, site, (self.modname, nm))
            if isinstance(n, ast.Attribute) and n.attr in DOC_READERS and not (
                    n.attr == "__doc__" and isinstance(n.ctx, (ast.Store, ast.Del))):
                # assigning `x.__doc__ = ...` writes a docstring, it does not read one
                self.docsites.add(site)
            if isinstance(n, ast.Name) and n.id in DOC_READERS:
                self.docsites.add(site)
            if isinstance(n, ast.Attribute):
                ch = self._chain(n)
                if ch is not None:
                    base, attrs = ch
                    if base in DOC_READERS or any(a in DOC_READERS for a in attrs[:-1]):
                        # `f.__doc__.split()`: the inner attribute of a chain reads the docstring too
                        self.docsites.add(site)
                    if local is None or base not in local or self._is_local_alias(base, aliases):
                        tg = self._resolve_name(base, aliases)
                        uses, finals = self._walk_chain(tg, attrs)
                        for u in uses:
                            self._add(self.uses, site, u)
                        if base == "__name__":
                            pass
                    continue  # whole chain handled
            if isinstance(n, ast.Name):
                if isinstance(n.ctx, ast.Load) and (local is None or n.id not in local
                                                    or self._is_local_alias(n.id, aliases)):
                    self._use_name(n.id, site, aliases)
                continue
            stack.extend(ast.iter_child_nodes(n))

    def _doctest_ns(self, n, site, local, aliases, cls_name):
        """`doctest_namespace[k] = v` / `doctest_namespace.update(...)` in a function that has pytest's
        doctest_namespace fixture: pytest injects that dict only into doctest items' globals, so a module object put
        there is observed only by doctests (recorded as the use (module, "*doctest*") instead of (module, "*"))."""
        vals, keys = None, []
        if isinstance(n, ast.Assign) and all(isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name)
                                             and t.value.id == "doctest_namespace" for t in n.targets):
            vals, keys = [n.value], [t.slice for t in n.targets]
        elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute) \
                and isinstance(n.value.func.value, ast.Name) and n.value.func.value.id == "doctest_namespace" \
                and n.value.func.attr in ("update", "setdefault", "__setitem__"):
            vals = list(n.value.args) + [k.value for k in n.value.keywords]
        if vals is None:
            return False
        for k in keys:
            self._visit_expr(k, site, local, aliases, cls_name)
        saved, self.uses = self.uses, {}
        try:
            for v in vals:
                self._visit_expr(v, site, local, aliases, cls_name)
        finally:
            got, self.uses = self.uses, saved
        for st, us in got.items():
            for m, nm in us:
                self._add(self.uses, st, (m, "*doctest*" if nm == "*" else nm))
        return True

    def _is_local_alias(self, name, aliases):
        if aliases:
            for tbl in aliases:
                if name in tbl:
                    return True
        return False

    def _use_name(self, name, site, aliases):
        if name in ("globals", "vars", "locals", "exec", "eval") and name not in self.module_binds:
            return
        tg = self._resolve_name(name, aliases)
        for t in tg:
            if t[0] == "mod":
                if t[1] in self.known:
                    self._add(self.uses, site, (t[1], "*"))
            elif t[0] == "self":
                self._add(self.uses, site, (t[1], t[2]))
            else:
                if t[1] in self.known or t[1] == self.modname:
                    self._add(self.uses, site, (t[1], t[2]))

    def _record_import(self, n, site, aliases):
        if isinstance(n, ast.Import):
            for a in n.names:
                parts = a.name.split(".")
                for k in range(1, len(parts) + 1):
                    m = ".".join(parts[:k])
                    if m in self.known:
                        self._add(self.imps, site, m)
        else:
            base = resolve_relative(self.modname, self.env.is_pkg, n.level, n.module)
            parts = base.split(".") if base else []
            for k in range(1, len(parts) + 1):
                m = ".".join(parts[:k])
                if m in self.known:
                    self._add(self.imps, site, m)
            for a in n.names:
                if a.name == "*":
                    if base in self.known:
                        self._add(self.uses, site, (base, "*star*"))
                    continue
                sub = base + "." + a.name if base else a.name
                if sub in self.known:
                    self._add(self.imps, site, sub)
                    self._add(self.uses, site, (base, a.name))
                elif base in self.known:
                    self._add(self.uses, site, (base, a.name))

    def _target_ref(self, node, local, aliases):
        """Resolve the object an expression refers to, for mutation tracking."""
        ch = self._chain(node)
        if ch is None:
            return []
        base, attrs = ch
        if local is not None and base in local and not self._is_local_alias(base, aliases):
            return []
        tg = self._resolve_name(base, aliases)
        uses, finals = self._walk_chain(tg, attrs)
        return finals

    def _record_store(self, t, site, local, aliases, cls_name):
        if isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                self._record_store(e, site, local, aliases, cls_name)
            return
        if isinstance(t, ast.Starred):
            self._record_store(t.value, site, local, aliases, cls_name)
            return
        if isinstance(t, (ast.Attribute, ast.Subscript)):
            base = t.value
            # cls.x = ..., cls.x[k] = ... inside a method: the class object is mutated
            root = base
            while isinstance(root, (ast.Attribute, ast.Subscript)):
                root = root.value
            if isinstance(root, ast.Name) and root.id == "cls" and cls_name:
                self._add(self.muts, site, (self.modname, cls_name))
                return
            if isinstance(t, ast.Attribute):
                refs = self._target_ref(t, local, aliases)
                for r in refs:
                    if r[0] == "attr":
                        self._add(self.muts, site, (r[1], r[2]))
                    elif r[0] == "obj":
                        self._add(self.muts, site, (r[1], r[2]))
                    elif r[0] == "ext":
                        self.ext.add(site)
                if refs:
                    return
            refs = self._target_ref(base, local, aliases)
            for r in refs:
                if r[0] in ("attr", "obj"):
                    self._add(self.muts, site, (r[1], r[2]))
                elif r[0] == "mod":
                    self._add(self.muts, site, (r[1], "*"))
                elif r[0] == "ext":
                    self.ext.add(site)
            return
        if isinstance(t, ast.Name) and local is None:
            self._add(self.muts, site, (self.modname, t.id))

    def _record_call(self, n, site, local, aliases, cls_name):
        f = n.func
        ch = self._chain(f)
        name = None
        if ch is not None:
            base, attrs = ch
            if local is not None and base in local and not self._is_local_alias(base, aliases):
                # method call on a local: cls.x.append(...) mutates the class
                if base == "cls" and attrs and cls_name:
                    self._add(self.muts, site, (self.modname, cls_name))
                return
            name = base
            tg = self._resolve_name(base, aliases)
            uses, finals = self._walk_chain(tg, attrs)
            for fin in finals:
                if fin[0] == "attr":
                    if fin[1] in self.known or fin[1] == self.modname:
                        self._add(self.calls, site, (fin[1], fin[2]))
                elif fin[0] == "obj":
                    # method call on a module-level object: may mutate it
                    self._add(self.muts, site, (fin[1], fin[2]))
                    self._add(self.calls, site, (fin[1], fin[2]))
                elif fin[0] == "ext":
                    dotted = fin[1]
                    if dotted in GLOBAL_STATE_CALLS or any(dotted.startswith(g + ".") for g in ("os.environ",)):
                        self.ext.add(site)
            # dynamic access helpers
            if not attrs and base in ("globals", "vars", "locals", "exec", "eval", "setattr", "__import__",
                                      "getattr", "delattr") and base not in self.module_binds:
                self._dynamic_builtin(base, n, site, local, aliases)
            dotted_targets = [t for t in tg if t[0] == "mod"]
            full = None
            if attrs and dotted_targets:
                full = dotted_targets[0][1] + "." + ".".join(attrs)
            elif not attrs:
                for t in tg:
                    if t[0] == "attr" and t[1] == "importlib" and t[2] == "import_module":
                        full = "importlib.import_module"
            if full == "importlib.import_module":
                self._dynamic_import(n, site)
            elif not attrs and base == "__import__" and base in self.module_binds:
                self._dynamic_import(n, site, recorded=False)
            if full in ("sys.modules.__getitem__",):
                pass
        else:
            # call on an arbitrary expression (e.g. decorator factory result)
            pass

    def _dynamic_builtin(self, base, n, site, local, aliases):
        if base in ("globals", "vars", "locals") and not n.args:
            self._add(self.uses, site, (self.modname, "*"))
            return
        if base in ("exec", "eval"):
            self._add(self.uses, site, (self.modname, "*"))
            if local is None:
                self.dynbind = True
            return
        if base in ("getattr", "setattr", "delattr", "vars") and n.args:
            refs = self._target_ref(n.args[0], local, aliases)
            const = None
            if len(n.args) > 1 and isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, str):
                const = n.args[1].value
            for r in refs:
                if r[0] == "mod":
                    key = (r[1], const if (const and base != "vars") else "*")
                    self._add(self.uses, site, key)
                    if base in ("setattr", "delattr"):
                        self._add(self.muts, site, key)
                        if r[1] == self.modname and local is None:
                            self.dynbind = True
            a0 = n.args[0]
            if isinstance(a0, ast.Subscript):  # getattr(sys.modules[__name__], ...)
                self._add(self.uses, site, (self.modname, "*"))
                if base in ("setattr", "delattr") and local is None:
                    self.dynbind = True
        if base == "__import__":
            self._dynamic_import(n, site, recorded=False)

    def _dynamic_import(self, n, site, recorded=True):
        """Dynamic import site. `recorded`: importlib.import_module calls are recorded at baseline (which module each
        call imported); builtins.__import__ calls are not (kind marked with a trailing "!")."""
        sfx = "" if recorded else "!"
        if not n.args:
            self._add(self.dynimp, site, ("any" + sfx, ""))
            return
        a = n.args[0]
        if isinstance(a, ast.Constant) and isinstance(a.value, str):
            self._add(self.dynimp, site, ("const" + sfx, a.value))
        elif isinstance(a, ast.JoinedStr) and a.values and isinstance(a.values[0], ast.Constant):
            self._add(self.dynimp, site, ("prefix" + sfx, str(a.values[0].value)))
        elif isinstance(a, ast.BinOp) and isinstance(a.op, ast.Add) and isinstance(a.left, ast.Constant) \
                and isinstance(a.left.value, str):
            self._add(self.dynimp, site, ("prefix" + sfx, a.left.value))
        else:
            self._add(self.dynimp, site, ("any" + sfx, ""))

    # -------------------------------------------------------------- load level
    def _visit_load(self, st, site, cls_stack, qual):
        """Visit a load-level statement (module or class body)."""
        if isinstance(st, FUNC):
            self._visit_expr(st, site, None, None, cls_stack[-1] if cls_stack else None)
            self._function(st, qual, aliases=[], enclosing_locals=[], cls_name=cls_stack[-1] if cls_stack else None)
            return
        if isinstance(st, ast.ClassDef):
            self._visit_expr(st, site, None, None, None)
            q = qual + [st.name]
            self.classes.append([".".join(q), first_line(st), st.end_lineno])
            for b in st.body:
                self._visit_load(b, site, cls_stack + [st.name], q)
            return
        # sniff interpreter-global effects at load level
        self._visit_expr_load(st, site, cls_stack, qual)

    def _visit_expr_load(self, st, site, cls_stack, qual):
        # compound statements may contain defs/classes: handle those as load-level definitions
        if isinstance(st, (ast.If, ast.Try, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)) or \
                (hasattr(ast, "TryStar") and isinstance(st, ast.TryStar)) or isinstance(st, ast.Match):
            for field, value in ast.iter_fields(st):
                if isinstance(value, list):
                    for v in value:
                        if isinstance(v, ast.stmt):
                            self._visit_load(v, site, cls_stack, qual)
                        elif isinstance(v, ast.ExceptHandler):
                            if v.type is not None:
                                self._visit_expr(v.type, site, None, None, None)
                            for b in v.body:
                                self._visit_load(b, site, cls_stack, qual)
                        elif isinstance(v, ast.match_case):
                            self._visit_expr(v.pattern, site, None, None, None)
                            if v.guard is not None:
                                self._visit_expr(v.guard, site, None, None, None)
                            for b in v.body:
                                self._visit_load(b, site, cls_stack, qual)
                        elif isinstance(v, ast.AST):
                            self._visit_expr(v, site, None, None, None)
                elif isinstance(value, ast.AST):
                    self._visit_expr(value, site, None, None, None)
            return
        self._visit_expr(st, site, None, None, cls_stack[-1] if cls_stack else None)
        if cls_stack and isinstance(st, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            pass

    # -------------------------------------------------------------- functions
    def _function(self, fn, qual, aliases, enclosing_locals, cls_name):
        q = qual + [fn.name]
        qn = ".".join(q)
        bid = "%s@%d" % (qn, first_line(fn))
        self.blocks.append([qn, first_line(fn), fn.lineno, fn.end_lineno])
        local = set()
        glob = set()
        for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs:
            local.add(a.arg)
        for a in (fn.args.vararg, fn.args.kwarg):
            if a is not None:
                local.add(a.arg)
        table = {}
        nested = []
        for st in fn.body:
            for n in self._scope_nodes(st):
                if isinstance(n, ast.Global):
                    glob.update(n.names)
                elif isinstance(n, ast.Nonlocal):
                    pass
                elif isinstance(n, FUNC) or isinstance(n, ast.ClassDef):
                    local.add(n.name)
                    nested.append(n)
                elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                    local.add(n.id)
                elif isinstance(n, (ast.Import, ast.ImportFrom)):
                    self.env.add_import(n, table)
                    for a in n.names:
                        if a.name != "*":
                            local.add(a.asname or a.name.split(".")[0])
                elif isinstance(n, ast.ExceptHandler) and n.name:
                    local.add(n.name)
                elif isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
                    local.add(n.name)
                elif isinstance(n, ast.NamedExpr):
                    tn = []
                    target_names(n.target, tn)
                    local.update(tn)
        local -= glob
        # names local to enclosing functions are free variables here (not module names), unless they are
        # import aliases of the enclosing function (then they are uses of the imported module/name)
        all_local = set(local)
        for el in enclosing_locals:
            all_local |= el
        new_aliases = aliases + [table]
        for st in fn.body:
            self._visit_expr(st, bid, all_local, new_aliases, cls_name)
        for n in nested:
            if isinstance(n, FUNC):
                self._function(n, q + ["<locals>"], new_aliases, enclosing_locals + [local], cls_name)
            else:
                self._nested_class(n, q + ["<locals>"], new_aliases, enclosing_locals + [local], bid)

    def _nested_class(self, c, qual, aliases, enclosing_locals, site):
        q = qual + [c.name]
        self.classes.append([".".join(q), first_line(c), c.end_lineno])
        all_local = set()
        for el in enclosing_locals:
            all_local |= el
        for b in c.body:
            if isinstance(b, FUNC):
                self._function(b, q, aliases, enclosing_locals, c.name)
            elif isinstance(b, ast.ClassDef):
                self._nested_class(b, q, aliases, enclosing_locals, site)
            else:
                self._visit_expr(b, site, all_local, aliases, c.name)

    def _scope_nodes(self, st):
        """Nodes of a function-body statement in the same scope (headers of nested defs, not their bodies)."""
        stack = [st]
        while stack:
            n = stack.pop()
            yield n
            if isinstance(n, FUNC):
                stack.extend(n.decorator_list)
                stack.extend(n.args.defaults)
                stack.extend(x for x in n.args.kw_defaults if x is not None)
                continue
            if isinstance(n, ast.ClassDef):
                stack.extend(n.decorator_list)
                stack.extend(n.bases)
                continue
            if isinstance(n, ast.Lambda):
                continue
            if isinstance(n, COMPS):
                for x in ast.walk(n):
                    if isinstance(x, ast.NamedExpr):
                        yield x
                continue
            stack.extend(ast.iter_child_nodes(n))


def _static_all(tree):
    """Static value of __all__ if it is a literal list/tuple of strings (possibly extended with += literals)."""
    names = None
    for st in tree.body:
        if isinstance(st, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            tgts = st.targets if isinstance(st, ast.Assign) else [st.target]
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in tgts):
                v = st.value
                vals = None
                if isinstance(v, (ast.List, ast.Tuple)) and all(
                        isinstance(e, ast.Constant) and isinstance(e.value, str) for e in v.elts):
                    vals = [e.value for e in v.elts]
                if vals is None:
                    return "dyn"
                if isinstance(st, ast.AugAssign):
                    names = (names or []) + vals
                else:
                    names = vals
        else:
            for n in ast.walk(st):
                if isinstance(n, ast.Name) and n.id == "__all__" and isinstance(n.ctx, ast.Store):
                    return "dyn"
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "__all__":
                    return "dyn"  # __all__.extend(...) / append
    return names


def summarize(src, relpath, modname, is_pkg, known):
    tree = parse(src, relpath)
    if tree is None:
        return None
    an = Analyzer(tree, modname, is_pkg, known)
    an.module_binds_non_import = set()
    for st in tree.body:
        if not isinstance(st, (ast.Import, ast.ImportFrom)):
            an.module_binds_non_import.update(bound_names(st))
    an.run()

    def lst(d):
        return {k: sorted("%s\0%s" % x if isinstance(x, tuple) and len(x) == 2 else x for x in v)
                for k, v in sorted(d.items())}

    return {
        "mod": modname, "pkg": is_pkg,
        "blocks": an.blocks, "classes": an.classes,
        "binds": sorted(an.module_binds), "all": _static_all(tree), "stars": sorted(set(an.env.stars)),
        "stmts": an.stmts,
        "uses": lst(an.uses), "muts": lst(an.muts), "calls": lst(an.calls),
        "imps": {k: sorted(v) for k, v in sorted(an.imps.items())},
        "dynimp": {k: sorted(["%s\0%s" % x for x in v]) for k, v in sorted(an.dynimp.items())},
        "ext": sorted(an.ext), "dynbind": an.dynbind, "docsites": sorted(an.docsites),
        "aliases": {k: sorted({tuple(t) for t in v}) for k, v in sorted(an.env.alias.items())},
        "fixtures": _fixture_names(tree),
    }


def _fixture_names(tree):
    """Load-level functions decorated as pytest fixtures: {function name: fixture name}."""
    out = {}
    for st in tree.body:
        for n in _defs_in_stmt(st):
            if not isinstance(n, FUNC):
                continue
            for d in n.decorator_list:
                f = d.func if isinstance(d, ast.Call) else d
                name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
                if "fixture" in name:
                    fx = n.name
                    if isinstance(d, ast.Call):
                        for k in d.keywords:
                            if k.arg == "name" and isinstance(k.value, ast.Constant):
                                fx = str(k.value.value)
                    out[n.name] = fx
    return out


# ===================================================================================== diff

class _Skel(ast.NodeTransformer):
    """Replace function bodies by `...`, so only headers (without docstrings) remain. With strip_class_doc, class
    docstrings are left out too (compared separately: diff_module "heads" with kind "class")."""

    def __init__(self, strip_class_doc=False):
        super().__init__()
        self.strip_class_doc = strip_class_doc

    def visit_ClassDef(self, node):
        if self.strip_class_doc and docstring_node(node.body) is not None:
            node = copy.copy(node)
            node.body = node.body[1:] or [ast.Pass()]
        return self.generic_visit(node)

    def _fn(self, node):
        # docstrings of functions are compared separately (diff_module "heads", doc_only)
        node = copy.copy(node)
        node.decorator_list = [self.visit(d) for d in node.decorator_list]
        node.body = [ast.Expr(ast.Constant(Ellipsis))]
        return node

    def visit_FunctionDef(self, node):
        return self._fn(node)

    def visit_AsyncFunctionDef(self, node):
        return self._fn(node)


def _skel(node, strip_class_doc=False):
    """Same result as _Skel(strip_class_doc).visit(copy.deepcopy(node)), without copying function bodies (they are
    replaced anyway): new nodes are shallow copies, the input is not changed."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        n2 = copy.copy(node)
        n2.decorator_list = [_skel(d, strip_class_doc) for d in node.decorator_list]
        n2.body = [ast.Expr(ast.Constant(Ellipsis))]
        return n2
    n2 = copy.copy(node)
    for f, v in ast.iter_fields(node):
        if isinstance(v, list):
            if f == "body" and strip_class_doc and isinstance(node, ast.ClassDef) and docstring_node(v) is not None:
                v = v[1:] or [ast.Pass()]
            setattr(n2, f, [_skel(x, strip_class_doc) if isinstance(x, ast.AST) else x for x in v])
        elif isinstance(v, ast.AST):
            setattr(n2, f, _skel(v, strip_class_doc))
    return n2


def _dump(node):
    return ast.dump(node, include_attributes=False)


def _fn_units(tree):
    """All functions: key (qualname, occurrence) -> (block id, head dump, body dump, node, top-level name,
    enclosing class qualname or None, enclosing function key or None)."""
    units = {}
    counts = {}

    def walk(body, qual, top, cls, encl, cdecos=()):
        for st in body:
            for n in _defs_in_stmt(st):
                if isinstance(n, FUNC):
                    q = qual + [n.name]
                    qn = ".".join(q)
                    k = counts.get(qn, 0)
                    counts[qn] = k + 1
                    key = (qn, k)
                    head_nodoc = _dump(_skel(n))
                    ds = docstring_node(n.body)
                    head = head_nodoc + "\0" + (ds.value.value if ds is not None else "")
                    body_wo_doc = n.body[1:] if docstring_node(n.body) else n.body
                    sk = [_dump(_skel(b)) for b in body_wo_doc]
                    units[key] = {"bid": "%s@%d" % (qn, first_line(n)), "head": head, "head_nodoc": head_nodoc,
                                  "body": sk, "node": n, "decorated": bool(n.decorator_list),
                                  "top": top or n.name, "cls": cls, "encl": encl, "lines": [first_line(n),
                                                                                           n.end_lineno],
                                  "decos": sorted({decorator_name(d) for d in n.decorator_list} | set(cdecos))}
                    walk(n.body, q + ["<locals>"], top or n.name, None, key)
                elif isinstance(n, ast.ClassDef):
                    q = qual + [n.name]
                    walk(n.body, q, top or n.name, ".".join(q), encl,
                         tuple(cdecos) + tuple(decorator_name(d) for d in n.decorator_list))

    walk(tree.body, [], None, None, None)
    return units


def _class_docs(tree):
    """Classes outside functions: key (qualname, occurrence) -> docstring, top-level name, enclosing class, and the
    decorators of the class and of its enclosing classes."""
    out = {}
    counts = {}

    def walk(body, qual, top, cdecos):
        for st in body:
            for n in _defs_in_stmt(st):
                if isinstance(n, ast.ClassDef):
                    q = qual + [n.name]
                    qn = ".".join(q)
                    k = counts.get(qn, 0)
                    counts[qn] = k + 1
                    ds = docstring_node(n.body)
                    decos = tuple(cdecos) + tuple(decorator_name(d) for d in n.decorator_list)
                    out[(qn, k)] = {"doc": ds.value.value if ds is not None else None, "top": top or n.name,
                                    "cls": ".".join(qual) or None, "decos": list(decos)}
                    walk(n.body, q, top or n.name, decos)

    walk(tree.body, [], None, ())
    return out


def decorator_name(d):
    """Dotted name of a decorator expression (`@a.b(...)` -> "a.b"); "?" when it is not a plain name chain."""
    f = d.func if isinstance(d, ast.Call) else d
    parts = []
    while isinstance(f, ast.Attribute):
        parts.append(f.attr)
        f = f.value
    if isinstance(f, ast.Name):
        return ".".join([f.id] + parts[::-1])
    return "?"


def _defs_in_stmt(st):
    """Function/class definitions directly in a statement (descending into compound statements, not into
    function or class bodies)."""
    if isinstance(st, (FUNC + (ast.ClassDef,))):
        yield st
        return
    for field, value in ast.iter_fields(st):
        if isinstance(value, list):
            for v in value:
                if isinstance(v, ast.stmt):
                    yield from _defs_in_stmt(v)
                elif isinstance(v, (ast.ExceptHandler, ast.match_case)):
                    for b in v.body:
                        yield from _defs_in_stmt(b)


def _class_members(cls_node):
    """Class body as {member name or '#i': dump} (methods by header only)."""
    out = {}
    for i, b in enumerate(cls_node.body):
        names = bound_names(b)
        d = _dump(_skel(b))
        key = ",".join(sorted(set(names))) if names else "#expr%d" % i
        out.setdefault(key, []).append(d)
    return out


def _import_map(stmts):
    m = {}
    for st in stmts:
        for a in st.names:
            if isinstance(st, ast.Import):
                nm = a.asname or a.name.split(".")[0]
                m.setdefault(nm, set()).add(("import", a.name, a.asname))
            else:
                nm = "*" if a.name == "*" else (a.asname or a.name)
                m.setdefault(nm, set()).add(("from", st.module, st.level, a.name))
    return m


def diff_module(old_src, new_src):
    """Compare two module versions. Returns a dict:
      noop: True if the ASTs are identical
      bodies: [old block id] whose body (statements, excluding docstring) changed
      heads:  [{"bid": old block id or None, "top": top-level name, "cls": class qualname or None, "name": ...}]
      load:   [{"old": [stmt indices], "new": [stmt indices], "binds": [...], "attrs": [...]}]
      new_fns: [qualname] of functions that only exist in the new version
    old_src None means the file is new; new_src None means it was deleted."""
    old = parse(old_src) if old_src is not None else ast.Module(body=[], type_ignores=[])
    new = parse(new_src) if new_src is not None else ast.Module(body=[], type_ignores=[])
    res = {"noop": False, "bodies": [], "heads": [], "load": [], "new_fns": [], "syntax_error": None}
    if old is None:
        res["syntax_error"] = "old"
        return res
    if new is None:
        res["syntax_error"] = "new"
        return res
    if _dump(old) == _dump(new):
        res["noop"] = True
        return res
    ou, nu = _fn_units(old), _fn_units(new)
    for key, u in ou.items():
        v = nu.get(key)
        if v is None:
            continue
        if u["body"] != v["body"]:
            res["bodies"].append(u["bid"])
        if u["head"] != v["head"]:
            res["heads"].append({"bid": u["bid"], "top": u["top"], "cls": u["cls"], "name": key[0],
                                 "doc_only": u["head_nodoc"] == v["head_nodoc"],
                                 "decorated": u["decorated"] or v["decorated"],
                                 "decos": sorted(set(u["decos"]) | set(v["decos"]))})
    for key, v in nu.items():
        if key not in ou:
            res["new_fns"].append(key[0])
    # class docstrings (classes outside functions): visible only as the class's __doc__, handled like function
    # docstrings (select: doc_change)
    oc_, nc_ = _class_docs(old), _class_docs(new)
    for key, u in oc_.items():
        v = nc_.get(key)
        if v is not None and u["doc"] != v["doc"]:
            res["heads"].append({"bid": None, "top": u["top"], "cls": u["cls"], "name": key[0], "doc_only": True,
                                 "kind": "class", "decorated": bool(u["decos"] or v["decos"]),
                                 "decos": sorted(set(u["decos"]) | set(v["decos"]))})
    # load level: skeleton of top-level statements (class docstrings left out: compared above)
    os_ = [_dump(_skel(s, True)) for s in old.body]
    ns_ = [_dump(_skel(s, True)) for s in new.body]
    sm = difflib.SequenceMatcher(a=os_, b=ns_, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        binds, attrs = set(), set()
        region = old.body[i1:i2] + new.body[j1:j2]
        imports_only = bool(region) and all(isinstance(s, (ast.Import, ast.ImportFrom)) for s in region)
        if region and all(isinstance(s, (ast.Import, ast.ImportFrom)) for s in region):
            # import lines: only names whose target appeared, disappeared or changed
            om, nm = _import_map(old.body[i1:i2]), _import_map(new.body[j1:j2])
            binds = {k for k in set(om) | set(nm) if om.get(k) != nm.get(k)}
        else:
            for s in region:
                binds.update(bound_names(s))
        # class statements present on both sides: which members changed
        oc = {s.name: s for s in old.body[i1:i2] if isinstance(s, ast.ClassDef)}
        nc = {s.name: s for s in new.body[j1:j2] if isinstance(s, ast.ClassDef)}
        for name in set(oc) | set(nc):
            if name in oc and name in nc:
                om, nm = _class_members(oc[name]), _class_members(nc[name])
                for k in set(om) | set(nm):
                    if om.get(k) != nm.get(k):
                        attrs.update(x for x in k.split(",") if not x.startswith("#"))
        res["load"].append({"old": list(range(i1, i2)), "new": list(range(j1, j2)), "binds": sorted(binds),
                            "attrs": sorted(attrs), "imports_only": imports_only,
                            "old_lines": [old.body[i1].lineno, old.body[i2 - 1].end_lineno] if i2 > i1 else None,
                            "new_lines": [new.body[j1].lineno, new.body[j2 - 1].end_lineno] if j2 > j1 else None})
    res["bodies"].sort()
    res["heads"].sort(key=lambda h: (h["bid"] or "", h["name"]))
    res["new_fns"].sort()
    return res
