// Name-level tightening for changes to a module's load-time code.
//
// The default for a change to top-level code of module M is "every test file that loaded M".
// When every changed top-level statement is a *declaration whose evaluation has no side effect
// and cannot throw* (imports, export lists, function/class/enum declarations, `const`/`let`
// with side-effect-free initialisers), the only way the change can be observed is through the
// bindings it declares. A module binding can only be read lexically (ES modules are strict, no
// `with`; a direct `eval` disables the analysis) or, if exported, through modules that import
// it. So the affected test files are those that executed code referring to an affected name:
//   * a reference inside a function body (evidence unit)  -> the test files that executed it;
//   * a reference in another side-effect-free top-level declaration -> that binding is
//     affected too (fixpoint);
//   * a reference in an export list / an exported declaration -> the exported name is affected
//     in every module that imports M (found through the module import graph recorded at
//     baseline; imports are matched by name, an over-approximation), recursively;
//   * anything that cannot be resolved (namespace object used as a value, dynamic import,
//     require, eval, side-effect statement, ...) -> the test files that loaded that module.
// Function bodies of changed statements keep their own evidence (tests that executed them).
import ts from 'typescript'
import { computeUnits, emit, flattenUnits, unitAt, hasModifier, ownTexts } from './units.mjs'

const K = ts.SyntaxKind

function leadingPure(node, text) {
  // annotation comment in the trivia right before the call (`/*@__PURE__*/ f()`), possibly
  // before a wrapping parenthesis
  let n = node
  while (n.parent && n.parent.kind === K.ParenthesizedExpression) n = n.parent
  return /\/\*\s*[@#]__PURE__\s*\*\//.test(text.slice(n.pos, node.getStart()))
}

function unwrap(e) {
  while (e && (e.kind === K.ParenthesizedExpression || e.kind === K.AsExpression || e.kind === K.SatisfiesExpression ||
    e.kind === K.NonNullExpression || e.kind === K.TypeAssertionExpression)) e = e.expression
  return e
}

const PURE_GLOBAL_CALLS = new Set(['Symbol', 'Object.freeze', 'Object.create', 'String', 'Number', 'Boolean',
  'BigInt', 'Array.of', 'Object.fromEntries', 'Object.assign'])
const PURE_GLOBAL_NEW = new Set(['Set', 'Map', 'WeakMap', 'WeakSet', 'RegExp'])
const SAFE_GLOBAL_IDS = new Set(['undefined', 'NaN', 'Infinity'])

function calleeName(e) {
  e = unwrap(e)
  if (e.kind === K.Identifier) return e.text
  if (e.kind === K.PropertyAccessExpression && unwrap(e.expression).kind === K.Identifier) {
    return `${unwrap(e.expression).text}.${e.name.text}`
  }
  return null
}

/**
 * Side-effect-free and non-throwing evaluation (conservative). `ids(name)` tells whether an
 * identifier may be read safely (a binding initialised before this statement runs).
 */
function sef(e, text, ids, shadowGlobals) {
  if (!e) return true
  e = unwrap(e)
  switch (e.kind) {
    case K.NumericLiteral: case K.StringLiteral: case K.BigIntLiteral: case K.NoSubstitutionTemplateLiteral:
    case K.TrueKeyword: case K.FalseKeyword: case K.NullKeyword:
    case K.ArrowFunction: case K.FunctionExpression:
      return true
    case K.RegularExpressionLiteral: {
      const t = e.text
      const i = t.lastIndexOf('/')
      try { new RegExp(t.slice(1, i), t.slice(i + 1)); return true } catch { return false }
    }
    case K.Identifier:
      return (SAFE_GLOBAL_IDS.has(e.text) && !shadowGlobals.has(e.text)) || ids(e.text)
    case K.TemplateExpression:
      return e.templateSpans.every((s) => {
        const x = unwrap(s.expression)
        return x.kind === K.NumericLiteral || x.kind === K.StringLiteral || x.kind === K.NoSubstitutionTemplateLiteral
      })
    case K.ArrayLiteralExpression:
      return e.elements.every((x) => x.kind !== K.SpreadElement && (x.kind === K.OmittedExpression || sef(x, text, ids, shadowGlobals)))
    case K.ObjectLiteralExpression:
      return e.properties.every((p) => {
        if (p.kind === K.SpreadAssignment) return false
        if (p.name && p.name.kind === K.ComputedPropertyName) {
          const x = unwrap(p.name.expression)
          if (!(x.kind === K.StringLiteral || x.kind === K.NumericLiteral)) return false
        }
        if (p.kind === K.PropertyAssignment) return sef(p.initializer, text, ids, shadowGlobals)
        if (p.kind === K.ShorthandPropertyAssignment) return !p.objectAssignmentInitializer && ids(p.name.text)
        return p.kind === K.MethodDeclaration || p.kind === K.GetAccessor || p.kind === K.SetAccessor
      })
    case K.PrefixUnaryExpression:
      if (e.operator === K.ExclamationToken) return sef(e.operand, text, ids, shadowGlobals)
      return isLiteral(e.operand)
    case K.TypeOfExpression: case K.VoidExpression:
      return sef(e.expression, text, ids, shadowGlobals)
    case K.BinaryExpression: {
      const op = e.operatorToken.kind
      if (op === K.AmpersandAmpersandToken || op === K.BarBarToken || op === K.QuestionQuestionToken ||
          op === K.CommaToken) return sef(e.left, text, ids, shadowGlobals) && sef(e.right, text, ids, shadowGlobals)
      if (op === K.EqualsEqualsEqualsToken || op === K.ExclamationEqualsEqualsToken) {
        return sef(e.left, text, ids, shadowGlobals) && sef(e.right, text, ids, shadowGlobals)
      }
      // arithmetic / bitwise / comparison: only on literals (no valueOf/toString calls)
      const arith = [K.PlusToken, K.MinusToken, K.AsteriskToken, K.SlashToken, K.PercentToken, K.AsteriskAsteriskToken,
        K.LessThanLessThanToken, K.GreaterThanGreaterThanToken, K.GreaterThanGreaterThanGreaterThanToken, K.AmpersandToken,
        K.BarToken, K.CaretToken]
      if (arith.includes(op)) return isLiteralish(e.left) && isLiteralish(e.right)
      return false
    }
    case K.ConditionalExpression:
      return sef(e.condition, text, ids, shadowGlobals) && sef(e.whenTrue, text, ids, shadowGlobals) && sef(e.whenFalse, text, ids, shadowGlobals)
    case K.CallExpression: {
      const args = e.arguments.every((a) => a.kind !== K.SpreadElement && sef(a, text, ids, shadowGlobals))
      if (!args) return false
      const n = calleeName(e.expression)
      if (leadingPure(e, text)) return !!n && (ids(n.split('.')[0]) || (PURE_GLOBAL_CALLS.has(n) && !shadowGlobals.has(n.split('.')[0])))
      return !!n && PURE_GLOBAL_CALLS.has(n) && !shadowGlobals.has(n.split('.')[0])
    }
    case K.NewExpression: {
      const args = (e.arguments || []).every((a) => a.kind !== K.SpreadElement && sef(a, text, ids, shadowGlobals) &&
        (unwrap(a).kind !== K.Identifier))
      if (!args) return false
      const n = calleeName(e.expression)
      if (leadingPure(e, text)) return !!n && ids(n.split('.')[0])
      return !!n && PURE_GLOBAL_NEW.has(n) && !shadowGlobals.has(n)
    }
    default:
      return false
  }
}
function isLiteral(e) {
  e = unwrap(e)
  return e.kind === K.NumericLiteral || e.kind === K.StringLiteral || e.kind === K.BigIntLiteral ||
    e.kind === K.NoSubstitutionTemplateLiteral
}
let PRIM = () => false // identifiers bound to primitive constants (set per statement check)
function isLiteralish(e) {
  e = unwrap(e)
  if (isLiteral(e)) return true
  if (e.kind === K.Identifier && PRIM(e.text)) return true
  if (e.kind === K.PrefixUnaryExpression) return isLiteral(e.operand)
  if (e.kind === K.BinaryExpression) return isLiteralish(e.left) && isLiteralish(e.right)
  if (e.kind === K.TemplateExpression) return e.templateSpans.every((x) => isLiteralish(x.expression))
  return false
}

function bindingNames(name, out) {
  if (!name) return out
  if (name.kind === K.Identifier) out.push(name.text)
  else if (name.kind === K.ObjectBindingPattern || name.kind === K.ArrayBindingPattern) {
    for (const el of name.elements) if (el.kind === K.BindingElement) bindingNames(el.name, out)
  }
  return out
}

/** Module-level facts of one parsed module. */
export function moduleFacts(text, file) {
  const info = computeUnits(text, file)
  const { sf } = info
  const stmts = []
  const imports = new Map() // local -> 'spec|imported'
  const nsImports = new Map() // local -> spec
  const requests = [] // ordered module requests (imports + export-from)
  const exportsLocal = new Map() // exported -> local (export lists, exported declarations)
  const reexports = new Map() // exported -> 'spec|imported'
  const stars = []
  let dynamic = false
  const declared = new Map() // top-level binding -> statement index
  sf.statements.forEach((s, idx) => {
    const out = []
    emit(s, sf, out, info.bodyToUnit, null)
    const st = { idx, node: s, text: out.join('\u0001'), names: [], exported: [], kind: 'other', start: s.getStart(sf), end: s.end }
    stmts.push(st)
    if (!st.text) { st.kind = 'type'; return }
    const exp = hasModifier(s, K.ExportKeyword)
    const dflt = hasModifier(s, K.DefaultKeyword)
    switch (s.kind) {
      case K.ImportDeclaration: {
        st.kind = 'import'
        const spec = s.moduleSpecifier.text
        requests.push(spec)
        const c = s.importClause
        if (c && !c.isTypeOnly) {
          if (c.name) { imports.set(c.name.text, `${spec}|default`); st.names.push(c.name.text) }
          const nb = c.namedBindings
          if (nb && nb.kind === K.NamespaceImport) { nsImports.set(nb.name.text, spec); st.names.push(nb.name.text) }
          if (nb && nb.kind === K.NamedImports) {
            for (const el of nb.elements) {
              if (el.isTypeOnly) continue
              imports.set(el.name.text, `${spec}|${(el.propertyName || el.name).text}`)
              st.names.push(el.name.text)
            }
          }
        }
        break
      }
      case K.ExportDeclaration: {
        if (s.isTypeOnly) { st.kind = 'type'; break }
        if (s.moduleSpecifier) {
          const spec = s.moduleSpecifier.text
          requests.push(spec)
          if (!s.exportClause) { st.kind = 'star'; stars.push(spec) } else if (s.exportClause.kind === K.NamespaceExport) {
            st.kind = 'reexport'
            reexports.set(s.exportClause.name.text, `${spec}|*`)
            st.exported.push(s.exportClause.name.text)
          } else {
            st.kind = 'reexport'
            for (const el of s.exportClause.elements) {
              if (el.isTypeOnly) continue
              reexports.set(el.name.text, `${spec}|${(el.propertyName || el.name).text}`)
              st.exported.push(el.name.text)
            }
          }
        } else if (s.exportClause && s.exportClause.kind === K.NamedExports) {
          st.kind = 'exportlist'
          for (const el of s.exportClause.elements) {
            if (el.isTypeOnly) continue
            exportsLocal.set(el.name.text, (el.propertyName || el.name).text)
            st.exported.push(el.name.text)
          }
        }
        break
      }
      case K.FunctionDeclaration:
        st.kind = 'decl'
        if (s.name) st.names.push(s.name.text)
        if (exp) { const en = dflt ? 'default' : s.name && s.name.text; if (en) { exportsLocal.set(en, s.name ? s.name.text : '*default*'); st.exported.push(en) } }
        break
      case K.ClassDeclaration:
        st.kind = 'decl'
        if (s.name) st.names.push(s.name.text)
        if (exp) { const en = dflt ? 'default' : s.name && s.name.text; if (en) { exportsLocal.set(en, s.name ? s.name.text : '*default*'); st.exported.push(en) } }
        break
      case K.EnumDeclaration:
        st.kind = 'decl'
        st.names.push(s.name.text)
        if (exp) { exportsLocal.set(s.name.text, s.name.text); st.exported.push(s.name.text) }
        break
      case K.VariableStatement:
        st.kind = 'decl'
        for (const d of s.declarationList.declarations) bindingNames(d.name, st.names)
        if (exp) for (const n of st.names) { exportsLocal.set(n, n); st.exported.push(n) }
        break
      case K.ExportAssignment:
        st.kind = s.isExportEquals ? 'other' : 'exportdefault'
        st.exported.push('default')
        exportsLocal.set('default', '*default*')
        break
      default:
        st.kind = 'other'
    }
    for (const n of st.names) if (!declared.has(n)) declared.set(n, idx)
  })
  // module access the import analysis cannot follow (AST, so comments/strings do not count)
  if (!dynamic && /import|require|eval|glob|Actual|Mock|Original/.test(text)) {
    const walk = (n) => {
      if (dynamic) return
      if (n.kind === K.CallExpression) {
        const c = n.expression
        if (c.kind === K.ImportKeyword) dynamic = true
        else if (c.kind === K.Identifier && (c.text === 'require' || c.text === 'eval' || c.text === 'importOriginal')) dynamic = true
        else if (c.kind === K.PropertyAccessExpression && /^(importActual|importMock|requireActual|requireMock|glob|globEager|resolve)$/.test(c.name.text) &&
          (c.name.text !== 'resolve' || (c.expression.kind === K.Identifier && c.expression.text === 'require'))) dynamic = true
      }
      if (n.kind === K.ImportEqualsDeclaration && n.moduleReference.kind === K.ExternalModuleReference) dynamic = true
      ts.forEachChild(n, walk)
    }
    walk(sf)
  }
  return { info, sf, stmts, imports, nsImports, requests, exportsLocal, reexports, stars, dynamic, declared,
    segs: flattenUnits(info.units, text.length) }
}

/** Is the evaluation of top-level statement `st` side-effect free (in module `F`)? */
function stmtSef(st, F, text) {
  const s = st.node
  const funcDecls = new Set(F.stmts.filter((x) => x.node.kind === K.FunctionDeclaration).flatMap((x) => x.names))
  const ids = (n) => F.imports.has(n) || F.nsImports.has(n) || funcDecls.has(n) ||
    (F.declared.has(n) && F.declared.get(n) < st.idx)
  const shadow = new Set(F.declared.keys())
  for (const k of F.imports.keys()) shadow.add(k)
  PRIM = (n) => primConst(F, n, st.idx)
  switch (st.kind) {
    case 'type': case 'import': case 'reexport': case 'exportlist': case 'star':
      return true
    case 'exportdefault':
      return sef(s.expression, text, ids, shadow)
    case 'decl':
      if (s.kind === K.FunctionDeclaration) return true
      if (s.kind === K.VariableStatement) return s.declarationList.declarations.every((d) => sef(d.initializer, text, ids, shadow))
      if (s.kind === K.EnumDeclaration) return s.members.every((m) => !m.initializer || isLiteralish(m.initializer) || unwrap(m.initializer).kind === K.StringLiteral)
      if (s.kind === K.ClassDeclaration) {
        if (s.modifiers && s.modifiers.some((m) => m.kind === K.Decorator)) return false
        for (const hc of s.heritageClauses || []) {
          if (hc.token !== K.ExtendsKeyword) continue
          for (const t of hc.types) if (!(unwrap(t.expression).kind === K.Identifier && ids(unwrap(t.expression).text))) return false
        }
        for (const m of s.members) {
          if (m.kind === K.ClassStaticBlockDeclaration) return false
          if (ts.canHaveDecorators(m) && ts.getDecorators(m)?.length) return false
          if (m.name && m.name.kind === K.ComputedPropertyName && !isLiteral(m.name.expression)) return false
          if (m.kind === K.PropertyDeclaration && hasModifier(m, K.StaticKeyword) && !sef(m.initializer, text, ids, shadow)) return false
        }
        return true
      }
      return false
    default:
      return false
  }
}

/** `n` is a top-level `const` declared before statement `before` with a primitive literal value. */
function primConst(F, n, before) {
  const idx = F.declared.get(n)
  if (idx == null || idx >= before) return false
  const s = F.stmts[idx].node
  if (s.kind !== K.VariableStatement || !(s.declarationList.flags & ts.NodeFlags.Const)) return false
  for (const d of s.declarationList.declarations) {
    if (d.name.kind === K.Identifier && d.name.text === n && d.initializer) {
      const saved = PRIM
      PRIM = (m) => m !== n && primConst(F, m, idx)
      const r = isLiteralish(d.initializer)
      PRIM = saved
      return r
    }
  }
  return false
}

function lcsMatch(a, b) {
  // a, b: arrays of strings; returns pairs [i, j] of a longest common subsequence
  const n = a.length
  const m = b.length
  const dp = Array.from({ length: n + 1 }, () => new Int32Array(m + 1))
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) {
    dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1])
  }
  const pairs = []
  let i = 0
  let j = 0
  while (i < n && j < m) {
    if (a[i] === b[j]) { pairs.push([i, j]); i++; j++ } else if (dp[i + 1][j] >= dp[i][j + 1]) i++
    else j++
  }
  return pairs
}

/** Value references to `names` in a module: [{name, pos}] (type positions, property names and
 * declaration names excluded; shadowing ignored = over-approximation). */
function references(F, names) {
  const out = []
  const sf = F.sf
  function visit(node, parent) {
    if (node.kind >= K.FirstTypeNode && node.kind <= K.LastTypeNode) return
    if (parent && parent.type === node) return
    if (node.kind === K.InterfaceDeclaration || node.kind === K.TypeAliasDeclaration) return
    if (node.kind === K.ImportDeclaration) return
    if (node.kind === K.ExportDeclaration && node.moduleSpecifier) return
    if (node.kind === K.Identifier && names.has(node.text) && parent) {
      const p = parent
      const isName = (p.name === node && (p.kind === K.PropertyAccessExpression || p.kind === K.PropertyAssignment ||
        p.kind === K.MethodDeclaration || p.kind === K.PropertyDeclaration || p.kind === K.GetAccessor ||
        p.kind === K.SetAccessor || p.kind === K.VariableDeclaration || p.kind === K.FunctionDeclaration ||
        p.kind === K.ClassDeclaration || p.kind === K.Parameter || p.kind === K.BindingElement ||
        p.kind === K.EnumDeclaration || p.kind === K.EnumMember || p.kind === K.JsxAttribute ||
        p.kind === K.LabeledStatement || p.kind === K.PropertySignature || p.kind === K.MethodSignature ||
        p.kind === K.FunctionExpression || p.kind === K.ClassExpression)) ||
        (p.kind === K.BindingElement && p.propertyName === node) ||
        (p.kind === K.ExportSpecifier && p.name === node && p.propertyName) ||
        p.kind === K.BreakStatement || p.kind === K.ContinueStatement || p.kind === K.QualifiedName
      if (!isName) out.push({ name: node.text, pos: node.getStart(sf), node, parent: p })
    }
    ts.forEachChild(node, (ch) => visit(ch, node))
  }
  visit(sf, null)
  return out
}

function stmtAt(F, pos) {
  for (const st of F.stmts) if (pos >= st.start && pos < st.end) return st
  return null
}

/**
 * Tighten a top-level change of `rel`. ctx: {B, headText(rel) -> string|null}
 * Returns {ok:false, reason} or {ok:true, tests:Set<int>, detail}
 */
export function tightenTopLevel(rel, oldText, newText, ctx) {
  const { B } = ctx
  let A, N
  try { A = moduleFacts(oldText, rel); N = moduleFacts(newText, rel) } catch (e) { return { ok: false, reason: 'parse error' } }
  if (A.dynamic || N.dynamic) return { ok: false, reason: 'eval/dynamic import in the module' }
  // module requests (evaluation order of dependencies) must be unchanged
  const dedupe = (xs) => [...new Set(xs)]
  if (JSON.stringify(dedupe(A.requests)) !== JSON.stringify(dedupe(N.requests))) return { ok: false, reason: 'imported modules changed' }
  if (JSON.stringify([...A.stars].sort()) !== JSON.stringify([...N.stars].sort())) return { ok: false, reason: 'export * changed' }
  const aStmts = A.stmts.filter((s) => s.kind !== 'type')
  const nStmts = N.stmts.filter((s) => s.kind !== 'type')
  const pairs = lcsMatch(aStmts.map((s) => s.text), nStmts.map((s) => s.text))
  const matchedA = new Set(pairs.map((p) => p[0]))
  const matchedN = new Set(pairs.map((p) => p[1]))
  const changedA = aStmts.filter((_, i) => !matchedA.has(i))
  const changedN = nStmts.filter((_, i) => !matchedN.has(i))
  for (const st of changedA) if (!stmtSef(st, A, oldText)) return { ok: false, reason: `load-time statement with possible side effects (line ${lineOf(oldText, st.start)})` }
  for (const st of changedN) if (!stmtSef(st, N, newText)) return { ok: false, reason: `load-time statement with possible side effects (new line ${lineOf(newText, st.start)})` }

  const unitsA = A.info.units
  const unitsN = N.info.units
  const taA = ownTexts(A.info)
  const taN = ownTexts(N.info)
  const evUnits = new Set()
  const childUnits = (F, st) => F.info.units[0].children.filter((u) => F.info.units[u].start >= st.start && F.info.units[u].end <= st.end)
  // matched statements: compare their nested units like diffUnits does
  const cmpUnits = (ia, ib) => {
    if (taA[ia] !== taN[ib]) { evUnits.add(ia); return }
    const ca = unitsA[ia].children
    const cb = unitsN[ib].children
    if (ca.length !== cb.length) { evUnits.add(ia); return }
    for (let i = 0; i < ca.length; i++) cmpUnits(ca[i], cb[i])
  }
  for (const [i, j] of pairs) {
    const ca = childUnits(A, aStmts[i])
    const cb = childUnits(N, nStmts[j])
    if (ca.length !== cb.length) { for (const u of ca) evUnits.add(u); continue }
    for (let k = 0; k < ca.length; k++) cmpUnits(ca[k], cb[k])
  }
  // changed statements: their function bodies keep their own evidence
  for (const st of changedA) for (const u of childUnits(A, st)) evUnits.add(u)

  // affected names in this module
  const local = new Set()
  const exported = new Set()
  for (const st of [...changedA, ...changedN]) {
    if (st.kind === 'import' || st.kind === 'reexport' || st.kind === 'exportlist' || st.kind === 'star') continue
    for (const n of st.names) local.add(n)
    for (const n of st.exported) exported.add(n)
  }
  const mapDiff = (m1, m2, out) => {
    for (const [k, v] of m1) if (m2.get(k) !== v) out.add(k)
    for (const [k, v] of m2) if (m1.get(k) !== v) out.add(k)
  }
  mapDiff(A.imports, N.imports, local)
  mapDiff(A.nsImports, N.nsImports, local)
  mapDiff(A.exportsLocal, N.exportsLocal, exported)
  mapDiff(A.reexports, N.reexports, exported)

  const tests = new Set()
  const notes = []
  const files = new Map() // rel -> facts (old version)
  files.set(rel, A)
  const loadedOf = (r) => (B.files[r] && B.files[r].loaded) || []
  const addEvUnit = (r, F, u) => {
    const E = B.files[r] && B.files[r].ev
    if (!E) return
    const stack = [u]
    let any = false
    while (stack.length) {
      const x = stack.pop()
      for (const i of E[x] || []) { tests.add(i); any = true }
      for (const c of F.info.units[x].children) stack.push(c)
    }
    return any
  }
  const fallback = (r, why) => {
    for (const i of loadedOf(r)) tests.add(i)
    notes.push(`${r}: ${why}`)
  }
  for (const u of evUnits) addEvUnit(rel, A, u)

  // fixpoint over (file, local names) and (file, exported names)
  const todoLocal = [[rel, local]]
  const todoExp = [[rel, exported]]
  const doneLocal = new Map()
  const doneExp = new Map()
  const importersOf = buildImporters(B)
  let guard = 0
  while ((todoLocal.length || todoExp.length) && guard++ < 100000) {
    if (todoLocal.length) {
      const [r, names0] = todoLocal.pop()
      const F = files.get(r)
      const seen = doneLocal.get(r) || new Set()
      doneLocal.set(r, seen)
      const names = new Set([...names0].filter((n) => !seen.has(n)))
      if (!names.size) continue
      for (const n of names) seen.add(n)
      const fileText = F.sf.text
      const newLocal = new Set()
      const newExp = new Set()
      for (const ref of references(F, names)) {
        const u = unitAt(F.segs, ref.pos)
        if (u !== 0) { addEvUnit(r, F, u); continue }
        const st = stmtAt(F, ref.pos)
        if (!st) { fallback(r, `reference to ${ref.name} outside statements`); continue }
        if (r === rel && changedA.includes(st)) continue
        if (st.kind === 'exportlist') {
          for (const [ex, lo] of F.exportsLocal) if (lo === ref.name) newExp.add(ex)
          continue
        }
        if ((st.kind === 'decl' || st.kind === 'exportdefault') && stmtSef(st, F, fileText)) {
          for (const nn of st.names) newLocal.add(nn)
          for (const ex of st.exported) newExp.add(ex)
          // namespace-like use (e.g. object literal) is captured through the new names
          continue
        }
        if (F.nsImports.has(ref.name)) { /* handled for importers below */ }
        fallback(r, `${ref.name} used by load-time code (line ${lineOf(fileText, ref.pos)})`)
      }
      // local names that are exported directly (export modifier handled through st.exported)
      for (const [ex, lo] of F.exportsLocal) if (names.has(lo)) newExp.add(ex)
      if (newLocal.size) todoLocal.push([r, newLocal])
      if (newExp.size) todoExp.push([r, newExp])
      continue
    }
    const [r, names0] = todoExp.pop()
    const seen = doneExp.get(r) || new Set()
    doneExp.set(r, seen)
    const names = new Set([...names0].filter((n) => !seen.has(n)))
    if (!names.size) continue
    for (const n of names) seen.add(n)
    const importers = importersOf.get(r) || []
    // completeness check: every test that loaded r must have loaded it through a recorded
    // importer (or be r itself / a setup file)
    const via = new Set()
    for (const imp of importers) for (const i of loadedOf(imp)) via.add(i)
    for (const i of loadedOf(r)) {
      if (via.has(i)) continue
      const t = B.tests[i]
      if (t[1] === r) { tests.add(i); continue }
      const setup = (B.projects || []).some((p) => p.name === t[0] && (p.setupFiles || []).includes(r))
      if (setup) { tests.add(i); continue }
      tests.add(i)
      if (notes.length < 50) notes.push(`${r}: loaded by ${t[1]} without a recorded importer`)
    }
    for (const imp of importers) {
      let F = files.get(imp)
      if (!F) {
        const txt = ctx.headText(imp)
        if (txt == null) { fallback(imp, 'importer not readable'); continue }
        const quick = [...names].some((n) => txt.includes(n)) || /export\s*\*/.test(txt) || n_default(names, txt)
        if (!quick) continue
        try { F = moduleFacts(txt, imp) } catch { fallback(imp, 'importer parse error'); continue }
        files.set(imp, F)
      }
      if (F.dynamic) { fallback(imp, 'dynamic import / require / eval'); continue }
      if (!F.requests.some((spec) => plausibleRequest(spec, r))) {
        // the edge exists in Vite's graph but no import in the source can name r: the import
        // was injected by a transform (JSX runtime, plugin) -> unresolvable
        fallback(imp, `imports ${r} without a matching import statement`)
        continue
      }
      const loc = new Set()
      const exp = new Set()
      for (const [lo, v] of F.imports) {
        const imported = v.slice(v.lastIndexOf('|') + 1)
        if (names.has(imported)) loc.add(lo)
      }
      for (const [ex, v] of F.reexports) {
        const imported = v.slice(v.lastIndexOf('|') + 1)
        if (imported === '*' || names.has(imported)) exp.add(ex)
      }
      if (F.stars.length) for (const n of names) if (n !== 'default') exp.add(n)
      // namespace imports: N.name accesses are references to name; other uses are unresolvable
      for (const ns of F.nsImports.keys()) {
        for (const ref of references(F, new Set([ns]))) {
          const p = ref.parent
          if (p.kind === K.PropertyAccessExpression && p.expression === ref.node) {
            if (!names.has(p.name.text)) continue
            const u = unitAt(F.segs, ref.pos)
            if (u !== 0) addEvUnit(imp, F, u)
            else fallback(imp, `${ns}.${p.name.text} used by load-time code`)
          } else if (p.kind === K.ExportSpecifier || p.kind === K.ShorthandPropertyAssignment ||
            p.kind === K.PropertyAssignment || true) {
            fallback(imp, `namespace ${ns} used as a value`)
            break
          }
        }
      }
      if (loc.size) todoLocal.push([imp, loc])
      if (exp.size) todoExp.push([imp, exp])
    }
  }
  if (guard >= 100000) return { ok: false, reason: 'name propagation did not converge' }
  return {
    ok: true, tests,
    detail: `names ${[...local, ...[...exported].map((x) => 'export ' + x)].slice(0, 12).join(', ')}` +
      (notes.length ? `; fallbacks: ${notes.slice(0, 6).join('; ')}` : ''),
  }
}

function plausibleRequest(spec, target) {
  const strip = (x) => x.replace(/\.[cm]?[jt]sx?$|\.json$/, '')
  const segs = spec.split('/').filter((x) => x && x !== '.' && x !== '..').map(strip)
  while (segs.length && segs[segs.length - 1] === 'index') segs.pop()
  const last = segs[segs.length - 1]
  if (!last) return true // './' or '..' -> directory index
  const tsegs = target.split('/').map(strip)
  return tsegs.includes(last)
}

function n_default(names, txt) { return names.has('default') && /import\s+[A-Za-z_$]/.test(txt) }

let importersCache = null
function buildImporters(B) {
  if (importersCache && importersCache.B === B) return importersCache.map
  const m = new Map()
  for (const [from, tos] of Object.entries(B.imports || {})) {
    for (const t of tos) {
      if (!m.has(t)) m.set(t, [])
      m.get(t).push(from)
    }
  }
  for (const v of m.values()) v.sort()
  importersCache = { B, map: m }
  return m
}

function lineOf(text, off) {
  let n = 1
  for (let i = 0; i < off && i < text.length; i++) if (text.charCodeAt(i) === 10) n++
  return n
}
