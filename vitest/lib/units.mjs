// "Evidence units" of a JS/TS module, computed from the TypeScript AST.
//
// Unit 0 is the module itself (code that runs when the module is evaluated). Every other unit
// is a region whose code only runs when something calls it after the module was loaded:
//   * the body of a function, method, accessor, constructor or arrow function (parameters and
//     the function header stay in the parent: `fn.length`, `fn.name` and default values are
//     visible or evaluated without running the body... default values run at call time, but
//     keeping them in the parent is the conservative choice);
//   * the initialiser of a non-static class field (runs when an instance is constructed).
// Units nest; unit ids are assigned in source order (pre-order), so they are stable for a
// given file content and parser version.
//
// For change classification every unit has an "own text": its normalised token stream with
// nested unit bodies replaced by a placeholder, comments/whitespace dropped and TypeScript
// type-only syntax (annotations, interfaces, type aliases, type-only imports/exports, `declare`
// statements, overload signatures, type arguments/parameters, `as`/`satisfies`/`!`) left out.
import ts from 'typescript'

export const JS_EXT = /\.(?:[cm]?[jt]sx?)$/i

export function scriptKind(file) {
  const m = /\.([cm]?[jt]sx?)$/i.exec(file)
  const e = m ? m[1].toLowerCase() : 'ts'
  if (e.endsWith('tsx')) return ts.ScriptKind.TSX
  if (e.endsWith('jsx')) return ts.ScriptKind.JSX
  if (e.endsWith('ts')) return ts.ScriptKind.TS
  return ts.ScriptKind.JS
}

export function parse(text, file) {
  // JS files may contain JSX (e.g. .js React components); TS parses .js as JSX-capable.
  return ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true, scriptKind(file))
}

export function hasModifier(node, kind) {
  const mods = ts.canHaveModifiers(node) ? ts.getModifiers(node) : undefined
  return !!mods && mods.some((m) => m.kind === kind)
}

function isFunctionLikeWithBody(node) {
  switch (node.kind) {
    case ts.SyntaxKind.FunctionDeclaration:
    case ts.SyntaxKind.FunctionExpression:
    case ts.SyntaxKind.ArrowFunction:
    case ts.SyntaxKind.MethodDeclaration:
    case ts.SyntaxKind.Constructor:
    case ts.SyntaxKind.GetAccessor:
    case ts.SyntaxKind.SetAccessor:
      return !!node.body
    default:
      return false
  }
}

/** Node that starts a unit, or null. Returns the node whose span is the unit. */
function unitBodyOf(node) {
  if (isFunctionLikeWithBody(node)) return node.body
  if (node.kind === ts.SyntaxKind.PropertyDeclaration && node.initializer &&
      !hasModifier(node, ts.SyntaxKind.StaticKeyword) && !hasModifier(node, ts.SyntaxKind.DeclareKeyword) &&
      node.parent && (ts.isClassDeclaration(node.parent) || ts.isClassExpression(node.parent))) {
    return node.initializer
  }
  return null
}

/**
 * Compute units. Returns {sf, units:[{id,start,end,parent,children:[],kind,name}]}.
 * start/end are character offsets of the unit body (start excludes leading trivia).
 */
export function computeUnits(text, file, sf = parse(text, file)) {
  const units = [{ id: 0, start: 0, end: text.length, parent: -1, children: [], kind: 'module', name: '' , node: sf }]
  const bodyToUnit = new Map()
  function visit(node, cur) {
    const body = unitBodyOf(node)
    if (body) {
      // header children (name, params, ...) belong to `cur`; the body opens a new unit
      ts.forEachChild(node, (ch) => {
        if (ch === body) {
          const u = { id: units.length, start: body.getStart(sf), end: body.end, parent: cur, children: [],
            kind: ts.SyntaxKind[node.kind], name: nameOf(node), node: body }
          units.push(u)
          units[cur].children.push(u.id)
          bodyToUnit.set(body, u.id)
          visit(body, u.id)
        } else {
          visit(ch, cur)
        }
      })
      return
    }
    ts.forEachChild(node, (ch) => visit(ch, cur))
  }
  // visit the body node itself for nested units
  function visitTop() { ts.forEachChild(sf, (ch) => visit(ch, 0)) }
  // `visit(body,u)` above calls visit on the body node, which may itself be a unit-starting node?
  // A body is a Block or an expression; an expression can be an arrow function (unit) -> handled
  // because visit() checks unitBodyOf(body) first.
  visitTop()
  return { sf, units, bodyToUnit }
}

function nameOf(node) {
  try {
    if (node.name && node.name.getText) return node.name.getText()
    const p = node.parent
    if (p && ts.isVariableDeclaration(p) && p.name) return p.name.getText()
    if (p && ts.isPropertyAssignment(p) && p.name) return p.name.getText()
    if (node.kind === ts.SyntaxKind.Constructor) return 'constructor'
  } catch {}
  return ''
}

// ------------------------------------------------------------------ own-text (normalised tokens)

export function isTypeOnlyDecl(node) {
  const k = node.kind
  if (k < ts.SyntaxKind.FirstNode && k !== ts.SyntaxKind.Identifier) return false
  if (k === ts.SyntaxKind.InterfaceDeclaration || k === ts.SyntaxKind.TypeAliasDeclaration) return true
  if (k === ts.SyntaxKind.IndexSignature || k === ts.SyntaxKind.CallSignature || k === ts.SyntaxKind.ConstructSignature) return true
  if (ts.isStatement(node) || ts.isClassElement(node) || k === ts.SyntaxKind.ModuleDeclaration) {
    if (hasModifier(node, ts.SyntaxKind.DeclareKeyword)) return true
  }
  if (k === ts.SyntaxKind.ImportDeclaration && node.importClause && node.importClause.isTypeOnly) return true
  if (k === ts.SyntaxKind.ImportEqualsDeclaration && node.isTypeOnly) return true
  if (k === ts.SyntaxKind.ExportDeclaration && node.isTypeOnly) return true
  if ((k === ts.SyntaxKind.ImportSpecifier || k === ts.SyntaxKind.ExportSpecifier) && node.isTypeOnly) return true
  if ((k === ts.SyntaxKind.FunctionDeclaration || k === ts.SyntaxKind.MethodDeclaration ||
       k === ts.SyntaxKind.Constructor) && !node.body) return true // overloads, abstract members
  if (k === ts.SyntaxKind.PropertyDeclaration && hasModifier(node, ts.SyntaxKind.AbstractKeyword)) return true
  if (k === ts.SyntaxKind.ModuleDeclaration && node.name && node.name.kind === ts.SyntaxKind.StringLiteral) return true
  if (k === ts.SyntaxKind.HeritageClause && node.token === ts.SyntaxKind.ImplementsKeyword) return true
  return false
}

export function emit(node, sf, out, bodyToUnit, self) {
  if (node !== self && bodyToUnit.has(node)) {
    out.push('\u0000U')
    return
  }
  if (node !== self && isTypeOnlyDecl(node)) return
  const k = node.kind
  if (k === ts.SyntaxKind.AsExpression || k === ts.SyntaxKind.SatisfiesExpression ||
      k === ts.SyntaxKind.NonNullExpression || k === ts.SyntaxKind.TypeAssertionExpression ||
      k === ts.SyntaxKind.ExpressionWithTypeArguments) {
    emit(node.expression, sf, out, bodyToUnit, self)
    return
  }
  const kids = node.getChildren(sf)
  if (kids.length === 0) {
    if (k === ts.SyntaxKind.EndOfFileToken) return
    let t = node.getText(sf)
    if (k === ts.SyntaxKind.JsxText) {
      t = t.split('\n').map((s) => s.trim()).filter(Boolean).join(' ')
      if (!t) return
    }
    out.push(t)
    return
  }
  const typeLists = []
  for (const key of ['typeArguments', 'typeParameters']) {
    const arr = node[key]
    if (arr && arr.length) typeLists.push(arr)
  }
  const typeChild = node.type && typeof node.type === 'object' ? node.type : null
  for (let i = 0; i < kids.length; i++) {
    const ch = kids[i]
    if (typeChild && ch === typeChild) continue
    if (typeChild && ch.kind === ts.SyntaxKind.ColonToken && kids[i + 1] === typeChild) { i++; continue }
    if (typeChild && ch.kind === ts.SyntaxKind.EqualsGreaterThanToken && kids[i + 1] === typeChild) {
      // function type `=> T` inside a type never reaches here (types are skipped whole)
    }
    if (typeLists.length && ch.kind === ts.SyntaxKind.SyntaxList &&
        typeLists.some((arr) => arr.pos === ch.pos && arr.end === ch.end)) {
      if (out.length && out[out.length - 1] === '<') out.pop()
      if (kids[i + 1] && kids[i + 1].kind === ts.SyntaxKind.GreaterThanToken) i++
      continue
    }
    if (ch.kind === ts.SyntaxKind.QuestionToken && (ts.isParameter(node) || ts.isPropertyDeclaration(node) ||
        ts.isMethodDeclaration(node))) continue
    if (ch.kind === ts.SyntaxKind.ExclamationToken && (ts.isPropertyDeclaration(node) || ts.isVariableDeclaration(node))) continue
    emit(ch, sf, out, bodyToUnit, self)
  }
}

/** Normalised own-text of every unit (array index = unit id). */
export function ownTexts(info) {
  const { sf, units, bodyToUnit } = info
  return units.map((u) => {
    const out = []
    emit(u.node, sf, out, bodyToUnit, u.node)
    return out.join('\u0001')
  })
}

/**
 * Compare two versions of a module. Returns
 *   {topLevel: bool, units: [old unit ids whose own text changed (outermost only)]}
 */
export function diffUnits(oldText, newText, file) {
  const a = computeUnits(oldText, file)
  const b = computeUnits(newText, file)
  const ta = ownTexts(a)
  const tb = ownTexts(b)
  const changed = []
  let topLevel = false
  function cmp(ia, ib) {
    if (ta[ia] !== tb[ib]) {
      if (ia === 0) topLevel = true
      else changed.push(ia)
      return
    }
    const ca = a.units[ia].children
    const cb = b.units[ib].children
    if (ca.length !== cb.length) { // cannot happen when own texts are equal; be safe
      if (ia === 0) topLevel = true
      else changed.push(ia)
      return
    }
    for (let i = 0; i < ca.length; i++) cmp(ca[i], cb[i])
  }
  cmp(0, 0)
  return { topLevel, units: changed, oldInfo: a, newInfo: b }
}

/** Sorted, disjoint [start,end,unitId] segments: innermost unit for every offset. */
export function flattenUnits(units, length) {
  // events: walk the unit tree; units are in pre-order and nested
  const segs = []
  function walk(id, start, end) {
    let pos = start
    for (const c of units[id].children) {
      const cu = units[c]
      if (cu.start > pos) segs.push([pos, cu.start, id])
      walk(c, cu.start, cu.end)
      pos = Math.max(pos, cu.end)
    }
    if (end > pos) segs.push([pos, end, id])
  }
  walk(0, 0, length)
  return segs
}

export function unitAt(segs, off) {
  let lo = 0
  let hi = segs.length - 1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    const s = segs[mid]
    if (off < s[0]) hi = mid - 1
    else if (off >= s[1]) lo = mid + 1
    else return s[2]
  }
  return 0
}
