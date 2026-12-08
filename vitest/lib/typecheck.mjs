// Vitest type-check test files (`typecheck.enabled`, `*.test-d.ts`): Vitest runs the project's
// checker (`tsc --noEmit -p <typecheck.tsconfig>`) in the main process and maps the type errors
// reported in a test file to that test file. Errors in any other file of the checked program are
// "source errors": they fail the run but no test file.
//
// What decides whether a type-check test file T fails is the type of everything T references:
// the files T imports or references (transitively: its closure), every global declaration of
// the checked program (script files, `declare global`, `declare module`), the compiler options
// and the installed packages. At baseline this module builds, with TypeScript's own program
// construction (the project's TypeScript when it can be loaded, else the engine's), the checked
// program of every type-check project and the closure of each type-check test file. `select`
// then uses only file membership (typecheckSelect below).
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'

export const TYPECHECK_INFO_VERSION = 2
// checkers that only type-check (run no project code); anything else is treated as an unknown
// program started by the main process
export const KNOWN_CHECKERS = new Set(['tsc', 'vue-tsc'])
// text that makes a module's declarations visible to files that do not import it
export const GLOBAL_DECL_RE = /\bdeclare\s+global\b|\bdeclare\s+module\s*['"`]/
// a line that makes a file a module (import/export at the start of a line)
export const MODULE_SYNTAX_RE = /^\s*(?:import|export)\b/m
// files a type checker can read as part of a program
export const TYPE_RELEVANT_RE = /\.(?:[cm]?[jt]sx?|json|vue|svelte|astro)$/i

async function loadTypeScript(dirAbs) {
  try {
    const req = createRequire(path.join(dirAbs, 'package.json'))
    const ts = req('typescript')
    if (ts && typeof ts.createProgram === 'function') return { ts, from: 'project' }
  } catch {}
  const m = await import('typescript')
  return { ts: m.default || m, from: 'engine' }
}

/**
 * Type-check information for one Vitest project.
 *   project: recorded project ({name, root, typecheck_config: {checker, tsconfig, build, allowJs}})
 *   testFiles: [[testIndex, relPath]] of its type-check test files
 * Returns {ok: true, ...membership} or {ok: false, reason}. ok:false makes `select` add every
 * type-check test file of the project for any change of a type-relevant file.
 */
export async function typecheckInfo(arena, project, testFiles, { deadline = Date.now() + 120000, maxTests = 400, tracked = null } = {}) {
  const tc = project.typecheck_config || {}
  const checker = path.basename(String(tc.checker || 'tsc')).replace(/\.(cmd|exe|js)$/, '')
  if (checker !== 'tsc') return { ok: false, reason: `checker ${tc.checker} (only tsc programs are rebuilt)` }
  if (tc.build) return { ok: false, reason: 'typecheck.build (tsc --build checks every referenced project)' }
  if (testFiles.length > maxTests) return { ok: false, reason: `${testFiles.length} type-check test files (more than ${maxTests})` }
  const rootAbs = path.resolve(arena, project.root || '.')
  let ts, from
  try { ({ ts, from } = await loadTypeScript(rootAbs)) } catch (e) { return { ok: false, reason: `typescript not loadable: ${e.message}` } }
  // another TypeScript version can resolve modules and read the configuration differently from
  // the checker the project runs: no program is rebuilt with the engine's own copy
  if (from !== 'project') return { ok: false, reason: "the project's TypeScript could not be loaded from its root" }
  const configPath = tc.tsconfig ? path.resolve(arena, tc.tsconfig) : ts.findConfigFile(rootAbs, ts.sys.fileExists)
  if (!configPath || !fs.existsSync(configPath)) return { ok: false, reason: `no tsconfig found for ${project.root}` }
  const rel = (abs) => path.relative(arena, abs).split(path.sep).join('/')
  const inRepo = (r) => !r.startsWith('..') && !path.isAbsolute(r) && !r.split('/').includes('node_modules')
  let parsed
  try {
    const diags = []
    parsed = ts.getParsedCommandLineOfConfigFile(configPath, tc.allowJs ? { allowJs: true, checkJs: true } : {},
      { ...ts.sys, onUnRecoverableConfigFileDiagnostic: (d) => diags.push(d) })
    if (!parsed || diags.length) return { ok: false, reason: `tsconfig ${rel(configPath)} could not be parsed` }
  } catch (e) { return { ok: false, reason: `tsconfig ${rel(configPath)}: ${e.message}` } }
  const options = { ...parsed.options, noEmit: true }
  // with preserveSymlinks a workspace package keeps its node_modules path: its files would be
  // taken for installed packages and left out of the program and the closures
  if (options.preserveSymlinks) return { ok: false, reason: 'preserveSymlinks (workspace packages keep their node_modules paths)' }
  const host = ts.createCompilerHost(options, true)
  const cache = new Map()
  const getSF = host.getSourceFile.bind(host)
  host.getSourceFile = (fileName, lv, onError, create) => {
    const k = `${fileName}\u0001${typeof lv === 'object' && lv ? `${lv.languageVersion}|${lv.impliedNodeFormat}` : lv}`
    if (!cache.has(k)) cache.set(k, getSF(fileName, lv, onError, create))
    return cache.get(k)
  }
  const progOf = (rootNames) => ts.createProgram({ rootNames, options, projectReferences: parsed.projectReferences, host })
  let full
  try { full = progOf(parsed.fileNames) } catch (e) { return { ok: false, reason: `program: ${e.message}` } }
  const fullFiles = new Map() // rel -> SourceFile
  for (const sf of full.getSourceFiles()) {
    const r = rel(sf.fileName)
    if (inRepo(r)) fullFiles.set(r, sf)
  }
  const closures = new Map() // rel -> Set(testIndex)
  for (const [ti, tf] of testFiles) {
    if (Date.now() > deadline) return { ok: false, reason: 'time limit for rebuilding the type-check programs reached' }
    if (!fullFiles.has(tf)) return { ok: false, reason: `type-check test file ${tf} is not part of the program of ${rel(configPath)}` }
    let p
    try { p = progOf([path.join(arena, tf)]) } catch (e) { return { ok: false, reason: `program of ${tf}: ${e.message}` } }
    for (const sf of p.getSourceFiles()) {
      const r = rel(sf.fileName)
      if (!inRepo(r)) continue
      if (!closures.has(r)) closures.set(r, new Set())
      closures.get(r).add(ti)
    }
  }
  const global = []
  for (const [r, sf] of fullFiles) {
    if (/\.json$/i.test(r)) continue
    if (!ts.isExternalModule(sf) || GLOBAL_DECL_RE.test(sf.text)) global.push(r)
  }
  // directories from which new files join the program through `include` (and `files`)
  const wildcard = {}
  for (const [d, flags] of Object.entries(parsed.wildcardDirectories || {})) {
    const r = rel(d)
    wildcard[r === '' ? '.' : r] = (flags & 1) === 1 // WatchDirectoryFlags.Recursive
  }
  const configFiles = new Set([rel(configPath)])
  try { for (const f of (parsed.options.configFile && parsed.options.configFile.extendedSourceFiles) || []) configFiles.add(rel(f)) } catch {}
  for (const ref of parsed.projectReferences || []) {
    const p = ref.path.endsWith('.json') ? ref.path : path.join(ref.path, 'tsconfig.json')
    configFiles.add(rel(p))
  }
  const closureOut = {}
  for (const r of [...closures.keys()].sort()) closureOut[r] = [...closures.get(r)].sort((a, b) => a - b)
  // derived files: files of the program inside the repository that git does not track (build
  // output such as a workspace package's dist/*.d.ts reached through its package.json "types").
  // They are produced from tracked sources by a build the engine does not see; which sources is
  // not recorded (often the same package, but code generators cross packages). The type-check
  // test files whose closure holds one are therefore selected by any change of a type-relevant
  // tracked file outside the program (rule typecheck-derived). Without the set of tracked files
  // every file counts as tracked (no derived files can be told apart): that is only the case for
  // callers outside baseline.mjs.
  const derived = tracked ? [...fullFiles.keys()].filter((r) => !tracked.has(r)).sort() : []
  const derivedSet = new Set(derived)
  const derivedTests = new Set()
  for (const r of derived) for (const ti of closures.get(r) || []) derivedTests.add(ti)
  return {
    ok: true,
    version: TYPECHECK_INFO_VERSION,
    typescript: `${ts.version} (${from})`,
    tsconfig: rel(configPath),
    config_files: [...configFiles].filter(inRepo).sort(),
    program: [...fullFiles.keys()].sort(),
    closures: closureOut,
    global: global.sort(),
    wildcard_dirs: wildcard,
    derived: derived.slice(0, 200),
    derived_count: derivedSet.size,
    derived_tests: [...derivedTests].sort((a, b) => a - b),
  }
}

/** Is this main-process spawn Vitest's own type checker for one of the recorded projects? */
export function isTypecheckSpawn(detail, projects) {
  const checkers = new Set()
  for (const p of projects || []) {
    if (!p.typecheck) continue
    const c = p.typecheck_config ? p.typecheck_config.checker : 'tsc'
    checkers.add(path.basename(String(c || 'tsc')).replace(/\.(cmd|exe|js)$/, ''))
  }
  // Vitest's argument patterns: 4.x `tsc --noEmit --pretty false --incremental ...`, 5.x
  // `tsc --pretty false --noEmit --incremental ...`. Build mode (`tsc --build --pretty false ...`,
  // no --noEmit) writes the output of the referenced projects, which runtime test files may load:
  // it stays an unknown program started by the main process (global-subprocess).
  const m = /^(?:spawn|spawnSync|execFile|execFileSync) (\S+) (--\S.*)$/s.exec(detail)
  if (!m) return false
  const args = ` ${m[2]} `
  if (!args.includes(' --pretty false ') || !args.includes(' --noEmit ') || args.includes(' --build ')) return false
  const cmd = path.basename(m[1]).replace(/\.(cmd|exe|js)$/, '')
  return KNOWN_CHECKERS.has(cmd) && checkers.has(cmd)
}

/**
 * Type-check test files selected by a change. Returns [{path, rule, detail, idxs}].
 *   changes: [{path, status}], oldText/newText: rel -> string|null
 * Rules (per type-check project):
 *   typecheck-closure: the file is in the closure of these type-check test files;
 *   typecheck-program: the file is in the checked program but in no closure (its type errors
 *     are source errors that fail the run), declares globals (or stopped being a module), is a
 *     new type-relevant file, or is one of the project's tsconfig files: every type-check test
 *     file of the project;
 *   typecheck-derived: a type-relevant tracked file that is not a test file, while the closure
 *     of these type-check test files holds derived files (in the repository, not tracked: build
 *     output a build step would regenerate from tracked sources);
 *   typecheck-unknown: no program information (other checker, `build`, rebuild failed): every
 *     type-check test file of the project for every change of a type-relevant file.
 */
export function typecheckSelect(B, changes, oldText, newText, isTsConfig) {
  const out = []
  const info = B.typecheck_info || {}
  const tcTests = new Set(B.typecheck_tests || [])
  for (const p of B.projects || []) {
    if (!p.typecheck) continue
    const name = p.name
    const all = (B.tests || []).map((t, i) => (t[0] === name && tcTests.has(i) ? i : -1)).filter((i) => i >= 0)
    if (!all.length) continue
    const I = info[name]
    const label = name || '(default)'
    if (I && I.ok && (I.version || 0) >= TYPECHECK_INFO_VERSION && !I._sets) {
      Object.defineProperty(I, '_sets', { value: { program: new Set(I.program), global: new Set(I.global), config: new Set(I.config_files) } })
    }
    const derivedRule = (c) => {
      if (!I.derived_tests || !I.derived_tests.length) return
      // test files (of any project) are not inputs of a build
      if (!B._testPaths) Object.defineProperty(B, '_testPaths', { value: new Set((B.tests || []).map((t) => t[1])) })
      if (B._testPaths.has(c.path)) return
      out.push({ path: c.path, rule: 'typecheck-derived', detail: `project ${label}: the checked program of these type-check test files uses files not tracked by git (build output, e.g. ${(I.derived || [])[0]}) that a build would regenerate from tracked sources: every such type-check test file`, idxs: I.derived_tests })
    }
    for (const c of changes) {
      const rel = c.path
      const typeRelevant = TYPE_RELEVANT_RE.test(rel) || isTsConfig(rel)
      if (!I || !I.ok || (I.version || 0) < TYPECHECK_INFO_VERSION) {
        const why = !I ? 'not recorded' : !I.ok ? I.reason : 'recorded by an older engine'
        if (typeRelevant) out.push({ path: rel, rule: 'typecheck-unknown', detail: `project ${label}: type-checked program unknown (${why}): every type-check test file`, idxs: all })
        continue
      }
      if (isTsConfig(rel) || I._sets.config.has(rel)) {
        out.push({ path: rel, rule: 'typecheck-program', detail: `project ${label}: TypeScript configuration: every type-check test file`, idxs: all })
        continue
      }
      if (!typeRelevant) continue
      const inProgram = I._sets.program.has(rel)
      const closure = I.closures[rel] || []
      const oldT = oldText(rel)
      const newT = newText(rel)
      // a module that loses its last import/export becomes a script: its declarations turn global
      const becameScript = oldT != null && newT != null && !/\.json$/i.test(rel) && MODULE_SYNTAX_RE.test(oldT) && !MODULE_SYNTAX_RE.test(newT)
      const isGlobal = I._sets.global.has(rel) || becameScript ||
        [oldT, newT].some((t) => t != null && GLOBAL_DECL_RE.test(t))
      if (c.status === 'A' && !inProgram) {
        // a new file joins the program through `include`, as a declaration file, or by taking
        // over the resolution of an import that existed before (`./x` now x.ts instead of
        // x/index.ts; x.ts next to x.js or x.d.ts; an import that did not resolve at baseline):
        // which of these applies is not decided here
        out.push({ path: rel, rule: 'typecheck-program', detail: `project ${label}: new file the checked program can pick up (included directory, declaration file, or an existing import now resolving to it): every type-check test file`, idxs: all })
        continue
      }
      // a tracked source can also be what a build turns into the derived files of other closures
      derivedRule(c)
      if (!inProgram && !closure.length) continue
      if (isGlobal) out.push({ path: rel, rule: 'typecheck-program', detail: `project ${label}: global declarations in the checked program: every type-check test file`, idxs: all })
      else if (closure.length) out.push({ path: rel, rule: 'typecheck-closure', detail: `project ${label}: imported or referenced (transitively) by these type-check test files`, idxs: closure })
      else out.push({ path: rel, rule: 'typecheck-program', detail: `project ${label}: in the checked program ${I.tsconfig} but imported by no type-check test file (its type errors fail the run as source errors): every type-check test file`, idxs: all })
    }
  }
  return out
}
