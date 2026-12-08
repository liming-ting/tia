// `select`: reads the change (recording's commit vs working tree), decides which test files to
// run. Runs no test and writes nothing. Output: tia/CONTRACT.md (schema_version 2) plus the
// Phase 1 fields (precise, safety, safety_reasons, load_level).
import fs from 'node:fs'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import picomatch from 'picomatch'
import { transformSync } from 'esbuild'
import { BUILTIN_IGNORE, BUILTIN_RUN_ALL, TS_PROJECT_CONFIG } from './config.mjs'
import { git, changedFiles, blobsAt, envFingerprint, sha1 } from './common.mjs'
import { diffUnits, JS_EXT } from './units.mjs'
import { tightenTopLevel } from './names.mjs'
import { typecheckSelect, isTypecheckSpawn } from './typecheck.mjs'

const HERE = path.dirname(fileURLToPath(import.meta.url))
export const SCHEMA_VERSION = 2

// rules (see README "Selection rules"):
//   evidence on data (the test read / owns / imported this changed non-code file):
//             data-read, snapshot-owner, data-module
//   evidence on code (the test executed / loaded this changed code):
//             executed-unit, name-level, loaded, test-file, test-importer, deleted-loaded, stale-baseline
//   safety:   uncovered, stale-baseline, new-file, non-isolated, subprocess, shared-file,
//             generated-input, global-subprocess, mock-file, tsconfig-emit, tsconfig-dynamic-import,
//             baseline-failed, typecheck-closure, typecheck-program, typecheck-unknown
//   run_all:  no-baseline, environment, global-config, unknown-file, new-file, main-process-read,
//             tsconfig-unverified

function cmp(a, b) { return a < b ? -1 : a > b ? 1 : 0 }

function loaderFor(file) {
  const m = /\.([cm]?)([jt]sx?)$/i.exec(file)
  if (!m) return null
  return m[2].toLowerCase()
}

/** esbuild output of a module (types and comments removed, all value imports kept). */
function transpile(text, file) {
  const loader = loaderFor(file)
  const opts = {
    loader, format: 'esm', target: 'esnext', jsx: 'preserve', legalComments: 'none', charset: 'utf8',
    sourcefile: 'x', tsconfigRaw: { compilerOptions: { verbatimModuleSyntax: true, useDefineForClassFields: true } },
  }
  try {
    return transformSync(text, opts).code
  } catch (e) {
    if (loader === 'js') {
      try { return transformSync(text, { ...opts, loader: 'jsx' }).code } catch {}
    }
    return null
  }
}

function leadingComments(text) {
  const m = /^(?:\s|\/\/[^\n]*\n|\/\*[\s\S]*?\*\/)*/.exec(text)
  return m ? m[0].replace(/\s+/g, ' ').trim() : ''
}

/** Commit the recording is for: `git merge-base HEAD REF` with --base, else HEAD. */
export function baseCommit(arena, ref) {
  if (ref) return git(arena, ['merge-base', 'HEAD', ref]).trim()
  return git(arena, ['rev-parse', 'HEAD']).trim()
}

function errorResult(base, msg) {
  return {
    schema_version: SCHEMA_VERSION, engine: 'vitest', status: 'error', error: msg, base,
    granularity: 'files', run_all: true, run_all_reasons: [], selected: [], groups: [], time: null,
    precise: [], safety: [], safety_reasons: [], changed: [],
  }
}

export async function select({ arena, baseline: bdirArg, store, base: ref }) {
  const t0 = process.hrtime.bigint()
  arena = path.resolve(arena)
  let commit
  try { commit = baseCommit(arena, ref) } catch (e) {
    return errorResult({ commit: null, ref: ref || null }, `cannot determine the base commit: ${String(e.message || e).slice(0, 500)}`)
  }
  let bdir = bdirArg
  if (!bdir) {
    if (!store) return errorResult({ commit, ref: ref || null }, 'select needs --store DIR (or --baseline DIR)')
    bdir = path.join(path.resolve(store), commit)
  }
  const bfile = path.join(bdir, 'baseline.json')
  if (!fs.existsSync(bfile)) return noBaseline(arena, store, commit, ref, t0)
  const B = JSON.parse(fs.readFileSync(bfile, 'utf8'))
  const res = await selectWith(arena, B, commit, ref)
  res.seconds = Math.round(Number(process.hrtime.bigint() - t0) / 1e6) / 1000
  return res
}

/** No recording for the base commit: run everything. The universe comes from the most recent
 *  recording in the store (if any) plus nothing else: the caller runs the whole suite anyway. */
function noBaseline(arena, store, commit, ref, t0) {
  let universe = []
  let durations = null
  if (store && fs.existsSync(store)) {
    let best = null
    for (const d of fs.readdirSync(store)) {
      const f = path.join(store, d, 'baseline.json')
      try {
        const st = fs.statSync(f)
        if (!best || st.mtimeMs > best[0]) best = [st.mtimeMs, f]
      } catch {}
    }
    if (best) {
      try {
        const B = JSON.parse(fs.readFileSync(best[1], 'utf8'))
        universe = [...new Set(B.tests.map((t) => t[1]))].sort(cmp)
        durations = B.durations
      } catch {}
    }
  }
  const reason = { path: '(baseline)', rule: 'no-baseline', detail: `no recording for commit ${commit} in the store` + (universe.length ? '' : '; test universe unknown') }
  return {
    schema_version: SCHEMA_VERSION, engine: 'vitest', status: 'ok', base: { commit, ref: ref || null },
    granularity: 'files', run_all: true, run_all_reasons: [reason], selected: universe, groups: [],
    // run everything: share 1; seconds from the store's most recent recording, else 1 s per file
    time: (() => { const t = durations ? Math.round(Object.values(durations).reduce((a, b) => a + Number(b), 0) * 1000) / 1000 : universe.length; return { selected_s: t, total_s: t, share: 1 } })(),
    changed: [], precise: [], safety: universe, safety_reasons: [{ ...reason, added: universe.length }], load_level: [],
    seconds: Math.round(Number(process.hrtime.bigint() - t0) / 1e6) / 1000,
  }
}

async function selectWith(arena, B, commit, ref) {
  const cfg = B.config
  const tests = B.tests // [project, file]
  const recCommit = B.head
  const allTestPaths = [...new Set(tests.map((t) => t[1]))].sort(cmp)
  const testPathSet = new Set(allTestPaths)
  const byPath = new Map()
  tests.forEach((t, i) => {
    if (!byPath.has(t[1])) byPath.set(t[1], [])
    byPath.get(t[1]).push(i)
  })
  const projects = B.projects || []

  const ignoreM = picomatch([...BUILTIN_IGNORE, ...cfg.ignore], { dot: true })
  const runAllM = picomatch([...BUILTIN_RUN_ALL, ...cfg.run_all, ...(B.force_rerun_triggers || [])], { dot: true })
  const tsConfigM = picomatch(TS_PROJECT_CONFIG, { dot: true })
  const userRunAllM = cfg.run_all.length ? picomatch([...cfg.run_all, ...(B.force_rerun_triggers || [])], { dot: true }) : () => false
  const configFiles = new Set(B.config_files || [])
  const mainReads = new Set((B.main && B.main.reads) || [])
  // type-check test files (Vitest `typecheck`): run by the checker in the main process, never in
  // a worker; selected by the type-checked program (typecheck.mjs). Recordings made before
  // engine 0.2 have no type-check information: their type-check test files are the uncovered
  // test files of type-check projects, and every type-relevant change selects them.
  const tcProjects = new Set(projects.filter((p) => p.typecheck).map((p) => p.name))
  const tcTestIdx = B.typecheck_tests ? new Set(B.typecheck_tests)
    : new Set((B.no_coverage || []).filter((i) => tcProjects.has(tests[i][0])))
  const tcTestPaths = new Set([...tcTestIdx].map((i) => tests[i][1]))
  if (!B.typecheck_tests) B = { ...B, typecheck_tests: [...tcTestIdx].sort((a, b) => a - b), typecheck_info: {} }
  const customSnapshots = projects.some((p) => p.snapshot_resolver)
  const includeMatchers = projects.map((p) => ({
    base: p.dir || p.root || '.',
    inc: (p.include || []).length ? picomatch(p.include, { dot: true }) : () => false,
    src: (p.includeSource || []).length ? picomatch(p.includeSource, { dot: true }) : () => false,
    exc: picomatch(p.exclude && p.exclude.length ? p.exclude : ['**/node_modules/**'], { dot: true }),
    tc: p.typecheck_config && (p.typecheck_config.include || []).length ? picomatch(p.typecheck_config.include, { dot: true }) : () => false,
    tcExc: p.typecheck_config && (p.typecheck_config.exclude || []).length ? picomatch(p.typecheck_config.exclude, { dot: true }) : () => false,
  }))
  // a new file is a test file if a project's include globs match it, or its includeSource globs
  // match it and it contains an in-source test block (Vitest's own rule)
  const looksLikeTest = (rel, text) => includeMatchers.some((m) => {
    const r = m.base === '.' ? rel : path.posix.relative(m.base, rel)
    if (r.startsWith('..') || m.exc(r) || m.exc(rel)) return false
    return m.inc(r) || (m.src(r) && text != null && text.includes('import.meta.vitest')) || (m.tc(r) && !m.tcExc(r) && !m.tcExc(rel))
  })

  let changes
  try {
    changes = changedFiles(arena, recCommit)
  } catch (e) {
    return errorResult({ commit, ref: ref || null }, `cannot diff against the recording's commit ${recCommit}: ${String(e.message || e).slice(0, 500)}`)
  }

  const precise = new Set() // test indices with evidence
  const groups = [] // {reason, rule, path, unit, detail, idxs}
  const newTests = new Set() // paths of new test files (not in baseline)
  const reasons = [] // safety reasons {path, rule, detail, idxs}
  const runAllReasons = []
  const changedOut = []
  let runAll = false
  const nameNotes = []
  let effective = false // a change that is not a proven no-op / docs

  const ev = (rule, rel, unit, idxs, detail = '') => {
    const s = [...new Set(idxs)]
    if (!s.length) return
    for (const i of s) precise.add(i)
    groups.push({ reason: 'evidence', rule, path: rel, unit: unit || '', detail, idxs: s })
  }
  const addSafety = (rel, rule, detail, idxs) => {
    reasons.push({ path: rel, rule, detail, idxs: [...new Set(idxs)].sort((a, b) => a - b) })
  }
  const forceAll = (rel, rule, detail) => {
    runAll = true
    runAllReasons.push({ path: rel, rule, detail })
    reasons.push({ path: rel, rule, detail, idxs: [] })
  }

  // environment
  const envNow = envFingerprint(arena)
  if (envNow.hash !== B.env.hash) forceAll('(environment)', 'environment', 'installed dependencies / Node.js differ from the baseline')
  // browser mode runs test files in a browser: no node:inspector coverage, no fs recording
  const browserProjects = (B.projects || []).filter((p) => p.browser).map((p) => p.name || '(root)')
  if (browserProjects.length && changes.length) forceAll('(browser)', 'browser-mode', `browser-mode projects are not supported: ${browserProjects.join(', ')}`)

  const olds = blobsAt(arena, recCommit, changes.filter((c) => c.status !== 'A').map((c) => c.path))
  const readNew = (rel) => {
    try { return fs.readFileSync(path.join(arena, rel)) } catch { return null }
  }
  const newTexts = new Map()
  for (const c of changes) if (c.status !== 'D') newTexts.set(c.path, readNew(c.path))

  const changedSet = new Map(changes.map((c) => [c.path, c.status]))
  const headText = (rel) => {
    if (changedSet.has(rel)) {
      const o = olds.get(rel)
      return o ? o.toString('utf8') : null
    }
    try { return fs.readFileSync(path.join(arena, rel), 'utf8') } catch { return null }
  }
  const tsChanges = [] // tsconfig/jsconfig changes for the re-transform check

  for (const c of changes) {
    const rel = c.path
    const F = B.files[rel]
    const read = F ? F.read : []
    const loaded = F ? F.loaded : []
    const graph = B.graph[rel] || []
    const oldBuf = olds.get(rel) || null
    const newBuf = newTexts.get(rel) || null
    const isJs = JS_EXT.test(rel) && !/\.d\.[cm]?ts$/.test(rel)
    const isDts = /\.d\.[cm]?ts$/.test(rel)
    const base = path.posix.basename(rel)
    ev('data-read', rel, '', read, 'read, listed or checked through fs by the test file at baseline') // always run readers

    // ---- configuration
    const isTsConfig = tsConfigM(rel) && !configFiles.has(rel) && !userRunAllM(rel)
    if (isTsConfig) {
      changedOut.push({ path: rel, class: 'config' })
      effective = true
      // runtime: re-transform check below; type-check test files: typecheckSelect
      tsChanges.push(rel)
      continue
    }
    if (runAllM(rel) || configFiles.has(rel)) {
      changedOut.push({ path: rel, class: 'config' })
      effective = true
      forceAll(rel, 'global-config', configFiles.has(rel) ? 'Vitest/Vite configuration or one of its imports / globalSetup or one of its imports' : 'configuration-like file (manifest, lockfile, Vite/Vitest config, .env, ...)')
      continue
    }

    // ---- test files
    const isBaselineTest = testPathSet.has(rel)
    const isNewTest = !isBaselineTest && c.status !== 'D' && looksLikeTest(rel, newBuf && newBuf.toString('utf8'))
    if (isBaselineTest || isNewTest) {
      let noop = false
      if (c.status === 'M' && isJs && oldBuf && newBuf) {
        const a = oldBuf.toString('utf8')
        const b = newBuf.toString('utf8')
        // a type-check test file's types are its test content: never a no-op
        if (!tcTestPaths.has(rel)) {
          const ta = transpile(a, rel)
          const tb = transpile(b, rel)
          noop = ta != null && ta === tb && leadingComments(a) === leadingComments(b)
        }
      }
      if (noop) {
        changedOut.push({ path: rel, class: 'noop' })
        continue
      }
      // a test file's own code runs only in its own worker: not an "effective" change for the
      // global safety rules (subprocess, no coverage, generated input)
      changedOut.push({ path: rel, class: 'test' })
      if (c.status !== 'D') {
        if (isBaselineTest) ev('test-file', rel, '', byPath.get(rel), 'the test file itself (every project it runs in)')
        else {
          newTests.add(rel)
          if (isJs) newFile(rel, true) // it is also a module other code may reach (glob, listing, mocks)
        }
      }
      // other test files may import this file (shared helpers named like tests, in-source tests)
      ev('test-importer', rel, '', loaded.filter((i) => tests[i][1] !== rel), 'test files that loaded this test file')
      continue
    }

    // ---- snapshots (Vitest's default location; a custom resolveSnapshotPath relies on fs evidence)
    if (!customSnapshots && /\.snap$/.test(rel) && path.posix.basename(path.posix.dirname(rel)) === '__snapshots__') {
      const tf = path.posix.join(path.posix.dirname(path.posix.dirname(rel)), base.replace(/\.snap$/, ''))
      const owners = byPath.get(tf) || []
      ev('snapshot-owner', rel, '', owners, `snapshot of ${tf}`)
      changedOut.push({ path: rel, class: 'noncode' })
      effective = true
      if (!owners.length && !read.length) forceAll(rel, 'unknown-file', 'snapshot file whose test file is unknown')
      continue
    }

    // ---- JS/TS source
    if (isJs || isDts) {
      if (c.status === 'A') {
        changedOut.push({ path: rel, class: 'source' })
        effective = true
        newFile(rel)
        continue
      }
      if (c.status === 'M' && oldBuf && newBuf) {
        const a = oldBuf.toString('utf8')
        const b = newBuf.toString('utf8')
        // a change that leaves the emitted JavaScript identical (types, comments) cannot change a
        // runtime test; type-check test files are handled separately (typecheckSelect)
        {
          const ta = transpile(a, rel)
          const tb = transpile(b, rel)
          if (ta != null && ta === tb) {
            changedOut.push({ path: rel, class: 'noop' })
            // with type-check projects, types are something the project tests: a test file that
            // runs a type checker or a build in a child process, or one with an incomplete
            // recording, can depend on this change, so the global safety rules stay on
            if (tcProjects.size) effective = true
            continue
          }
        }
        if (isDts) { // declaration files have no runtime code (type-check test files: typecheckSelect)
          changedOut.push({ path: rel, class: 'source' })
          effective = true
          continue
        }
        changedOut.push({ path: rel, class: 'source' })
        effective = true
        if (!F || !loaded.length) {
          if (mainReads.has(rel) && !graph.length) {
            forceAll(rel, 'main-process-read', 'module read by the main process (plugin, globalSetup) but loaded by no test file')
            continue
          }
          addSafety(rel, 'uncovered', 'no test file loaded this module at baseline: Vitest import graph', graph)
          continue
        }
        if (F.sha1 && F.sha1 !== sha1(oldBuf)) {
          ev('stale-baseline', rel, '', loaded, 'file differs from the recorded version: every test file that loaded it')
          addSafety(rel, 'stale-baseline', 'file differs from the baseline version: loaded-by + import graph', graph)
          continue
        }
        let d
        try { d = diffUnits(a, b, rel) } catch (e) { d = null }
        if (!d) {
          ev('loaded', rel, '', loaded, 'could not parse the change: every test file that loaded the module')
          addSafety(rel, 'load-level', 'could not parse: import graph', graph)
          continue
        }
        if (d.topLevel || !d.units.length) {
          // code that runs when the module is evaluated: every test file that loaded it,
          // narrowed to the users of the affected bindings when the changed statements are
          // side-effect-free declarations (names.mjs)
          let t = { ok: false }
          if (d.topLevel && transpile(b, rel) != null) {
            try { t = tightenTopLevel(rel, a, b, { B, headText }) } catch (e) { t = { ok: false, reason: String(e && e.message) } }
          }
          if (t.ok) ev('name-level', rel, '(load-time)', [...t.tests], t.detail)
          else ev('loaded', rel, '(load-time)', loaded, `load-time code changed: every test file that loaded the module (${t.reason || 'no tightening'})`)
          nameNotes.push({ path: rel, tightened: !!t.ok, detail: t.ok ? t.detail : (t.reason || 'no tightening') })
          continue
        }
        const units = d.oldInfo.units
        for (const u of d.units) {
          const evs = new Set()
          const stack = [u]
          while (stack.length) {
            const x = stack.pop()
            for (const i of F.ev[x] || []) evs.add(i)
            for (const ch of units[x].children) stack.push(ch)
          }
          const uname = `${units[u].name || '<anonymous>'}`
          if (evs.size) ev('executed-unit', rel, uname, [...evs], `${units[u].kind} (line ${lineOf(a, units[u].start)}) executed by these test files`)
          else addSafety(rel, 'uncovered', `${units[u].kind} ${uname} (line ${lineOf(a, units[u].start)}) not executed by any test file: Vitest import graph`, graph)
        }
        continue
      }
      // deleted
      changedOut.push({ path: rel, class: 'source' })
      effective = true
      if (loaded.length) ev('deleted-loaded', rel, '', loaded, 'deleted module: every test file that loaded it')
      else addSafety(rel, 'uncovered', 'deleted file not loaded at baseline: Vitest import graph', graph)
      continue
    }

    // ---- non-code files
    if (loaded.length || read.length) {
      ev('data-module', rel, '', loaded, 'non-code module loaded by these test files')
      changedOut.push({ path: rel, class: 'noncode' })
      effective = true
      if (mainReads.has(rel) && !loaded.length) forceAll(rel, 'main-process-read', 'file read by the main process during the run (plugin, globalSetup, Vite)')
      continue
    }
    if (mainReads.has(rel)) {
      changedOut.push({ path: rel, class: 'noncode' })
      effective = true
      forceAll(rel, 'main-process-read', 'file read by the main process during the run (plugin, globalSetup, Vite) and by no test file')
      continue
    }
    const ignorable = ignoreM(rel) && !referencedByConfig(arena, rel, B)
    if (c.status === 'A') {
      changedOut.push({ path: rel, class: ignorable ? 'ignored' : 'noncode' })
      if (!ignorable) { effective = true; newFile(rel) }
      continue
    }
    if (graph.length) {
      changedOut.push({ path: rel, class: 'noncode' })
      effective = true
      addSafety(rel, 'uncovered', 'imported in Vitest import graph but not loaded at baseline', graph)
      continue
    }
    if (ignorable) {
      changedOut.push({ path: rel, class: 'ignored' })
      continue
    }
    changedOut.push({ path: rel, class: 'noncode' })
    effective = true
    forceAll(rel, 'unknown-file', ignoreM(rel) ? 'documentation-like file named by a test/build configuration file' : 'non-code file that no test loaded or read at baseline')
  }

  function newFile(rel, isTest = false) {
    // A new file can only matter through code that refers to it. Changed files that import it
    // are covered by their own evidence; otherwise look for directory listings, existence
    // checks, import.meta.glob patterns and module-mock directories that could pick it up.
    const idxs = new Set()
    const why = []
    const F = B.files[rel]
    if (F) for (const i of F.read) idxs.add(i) // existence checks of this exact path
    if (F && F.read.length) why.push('existence check')
    let d = path.posix.dirname(rel)
    while (true) {
      const k = d === '.' ? '' : d
      for (const i of B.dirs[k] || []) idxs.add(i)
      if (B.dirs[k]) why.push(`directory ${d} listed`)
      if (d === '.' || d === '' || d === '/') break
      d = path.posix.dirname(d)
    }
    for (const g of B.glob_users || []) {
      const pats = globPatterns(arena, g)
      const gd = path.posix.dirname(g)
      for (const p of pats) {
        const abs = p.startsWith('/') ? p.slice(1) : path.posix.normalize(path.posix.join(gd, p))
        if (picomatch(abs, { dot: true })(rel)) {
          for (const i of (B.files[g] && B.files[g].loaded) || []) idxs.add(i)
          why.push(`import.meta.glob in ${g}`)
        }
      }
    }
    // a new file in a __mocks__ directory replaces a module for test files that mock it
    const mm = /(^|\/)__mocks__\//.exec(rel)
    if (mm) {
      for (const i of B.mock_users || []) idxs.add(i)
      const sib = rel.replace(/(^|\/)__mocks__\//, '$1').replace(/\.[^./]+$/, '')
      for (const [f, info] of Object.entries(B.files)) {
        if (f.replace(/\.[^./]+$/, '') === sib) for (const i of info.loaded) idxs.add(i)
      }
      why.push('__mocks__ directory (test files using vi.mock, loaders of the mocked module)')
    }
    const referenced = changes.some((c2) => c2.path !== rel && newTexts.get(c2.path) &&
      refersTo(newTexts.get(c2.path).toString('utf8'), c2.path, rel))
    if (idxs.size || why.length) {
      addSafety(rel, mm ? 'mock-file' : 'new-file', `new file reachable via ${why.join(', ')}`, [...idxs])
    } else if (referenced) {
      addSafety(rel, 'new-file', 'new file referenced by another changed file (covered by that file)', [])
    } else if (isTest) {
      // nothing else reaches the new test file
    } else if (JS_EXT.test(rel)) {
      addSafety(rel, 'new-file', 'new module that no changed file imports and no glob/listing reaches', [])
    } else {
      forceAll(rel, 'new-file', 'new non-code file not referenced by any changed file')
    }
  }

  // ---- TypeScript/JavaScript project configuration: affects a test only through what Vite
  // (and the project's plugins) emit for the modules it loads, or through a test reading it.
  // Re-transform every module the tests loaded with the new configuration and compare with the
  // baseline; any doubt runs everything.
  if (tsChanges.length && !runAll) {
    const r = retransformCheck(arena, B)
    if (!r.ok) {
      for (const t of tsChanges) forceAll(t, 'tsconfig-unverified', `could not verify the effect on emitted code: ${r.reason}`)
    } else {
      const label = tsChanges.join(', ')
      if (r.affected.size) {
        const mods = [...r.affected.keys()]
        const idxs = [...new Set([...r.affected.values()].flat())]
        addSafety(tsChanges[0], 'tsconfig-emit', `Vite emits different code or resolves imports differently after the change of ${label} for ${mods.length} module(s) (${mods.slice(0, 8).join(', ')}${mods.length > 8 ? ', ...' : ''}): test files that loaded them`, idxs)
      }
      // computed import() specifiers are resolved at run time, outside the transform: only options
      // that can change module resolution matter for them
      const resolving = tsChanges.filter((t) => tsResolutionMayChange(olds.get(t), newTexts.get(t)))
      if (r.dynamicUsers.length && resolving.length) addSafety(resolving[0], 'tsconfig-dynamic-import', `test files that loaded modules with computed dynamic imports (resolved at run time); ${resolving.join(', ')} changed options other than emit/type-checking ones`, r.dynamicUsers)
      nameNotes.push({ path: label, tightened: true, detail: `re-transform: ${r.checked} module transforms compared, ${r.affected.size} changed` })
    }
  }

  // ---- type-check test files: by the type-checked program, for every changed file (also for
  // changes that are no-ops at run time: types are what these test files test)
  const runtimeIdx = B.runtime_tests ? new Set(B.runtime_tests) : null
  const tcOnly = (i) => tcTestIdx.has(i) && !(runtimeIdx && runtimeIdx.has(i))
  if (tcTestIdx.size && !runAll) {
    const oldT = (rel) => { const o = olds.get(rel); return o ? o.toString('utf8') : null }
    const newT = (rel) => { const n = newTexts.get(rel); return n ? n.toString('utf8') : null }
    const isTsCfg = (rel) => tsConfigM(rel)
    for (const r of typecheckSelect(B, changes, oldT, newT, isTsCfg)) {
      // the changed type-check test file itself is already selected (test-file)
      const idxs = r.idxs.filter((i) => !(tests[i][1] === r.path))
      if (idxs.length) addSafety(r.path, r.rule, r.detail, idxs)
    }
  }

  // ---- widening for evidence that may be attributed to the wrong test file
  // (type-check-only test files never run in a worker: no shared module state)
  const testsOfProject = (pn) => tests.map((t, i) => (t[0] === pn && !tcOnly(i) ? i : -1)).filter((i) => i >= 0)
  // projects without isolation share module instances between test files: a module loaded by
  // one test file of such a project may be used by all of them
  const nonIsolated = new Map()
  for (const p of projects) {
    // vm pools evaluate every module again in a fresh context per test file (their resolved
    // `isolate` is false, but module instances are not shared)
    if (/^vm/.test(p.pool || '')) continue
    if (p.isolate === false) nonIsolated.set(p.name, 'runs without isolation (isolate: false)')
    else if (p.shared_workers && !/^vm/.test(p.pool || '')) nonIsolated.set(p.name, 'test files shared a worker at baseline')
  }
  if (nonIsolated.size && !runAll) {
    for (const c of changes) {
      const F = B.files[c.path]
      const cl = changedOut.find((x) => x.path === c.path)
      if (!cl || cl.class === 'noop' || cl.class === 'ignored') continue
      const idx = F ? [...F.loaded, ...F.read] : []
      const projs = new Set(idx.filter((i) => !tcOnly(i)).map((i) => tests[i][0]).filter((n) => nonIsolated.has(n)))
      // a change nobody loaded (new / uncovered) in a shared project: same widening
      if (!F || !F.loaded.length) {
        for (const r of reasons) if (r.path === c.path && !r.rule.startsWith('typecheck-')) for (const i of r.idxs) if (!tcOnly(i) && nonIsolated.has(tests[i][0])) projs.add(tests[i][0])
      }
      for (const pn of [...projs].sort()) addSafety(c.path, 'non-isolated', `project ${pn || '(default)'} ${nonIsolated.get(pn)}`, testsOfProject(pn))
    }
  }

  const testFilesOf = (idxs) => idxs.map((i) => tests[i][1])
  // test files without any coverage at baseline (crashed before reporting): no evidence at all
  const noCov = (B.no_coverage || []).slice().sort((a, b) => a - b)
  if (effective && noCov.length && !runAll) {
    addSafety('(no coverage)', 'uncovered', `test files that reported no coverage at baseline: ${[...new Set(testFilesOf(noCov))].join(', ')}`, noCov)
  }
  // test files that failed (or timed out) during the baseline run: their recording stops at the
  // failure, so code they run after it in a passing run has no evidence
  const failedIdx = (B.failed_runtime_tests || legacyFailed(B)).slice().sort((a, b) => a - b)
  if (effective && failedIdx.length && !runAll) {
    addSafety('(baseline failures)', 'baseline-failed', `test files that failed or timed out during the baseline run (recording incomplete): ${[...new Set(testFilesOf(failedIdx))].join(', ')}`, failedIdx)
  }
  // tests that spawned subprocesses / workers: their coverage is incomplete
  const spawnedIdx = Object.keys(B.spawned || {}).map(Number).sort((a, b) => a - b)
  if (effective && spawnedIdx.length && !runAll) {
    addSafety('(subprocess)', 'subprocess', `test files that spawned subprocesses at baseline (coverage incomplete): ${[...new Set(testFilesOf(spawnedIdx))].join(', ')}`, spawnedIdx)
  }
  // test files that loaded or read files generated during the run outside the test workers
  const gen = B.generated || []
  if (effective && gen.length && !runAll) {
    const idx = new Set()
    for (const g of gen) for (const i of [...(B.files[g]?.loaded || []), ...(B.files[g]?.read || [])]) idx.add(i)
    addSafety('(generated)', 'generated-input', `test files that used files generated during the run (${gen.slice(0, 5).join(', ')}${gen.length > 5 ? ', ...' : ''})`, [...idx])
  }
  // the main process (globalSetup, plugins) started subprocesses: tests may talk to code the
  // recording cannot see
  const mainSpawned = mainSpawns(B)
  if (effective && mainSpawned.length && !runAll) {
    addSafety('(main process)', 'global-subprocess', `the main process started subprocesses during the run: ${mainSpawned.slice(0, 3).join(' | ')}`, tests.map((_, i) => i))
  }

  // ---- data flowing between test files through the disk: whenever a writer is selected, its
  // readers are too (fixpoint)
  const flows = B.flows || {}
  if (!runAll && Object.keys(flows).length) {
    const sel = new Set([...precise, ...reasons.flatMap((r) => r.idxs)])
    // a test path selected in one project runs in all its projects
    for (const i of [...sel]) for (const j of byPath.get(tests[i][1]) || []) sel.add(j)
    const queue = [...sel].sort((a, b) => a - b)
    const added = new Map()
    while (queue.length) {
      const i = queue.shift()
      for (const [j, p] of Object.entries(flows[i] || {})) {
        const jj = Number(j)
        if (sel.has(jj)) continue
        sel.add(jj)
        for (const k of byPath.get(tests[jj][1]) || []) sel.add(k)
        added.set(jj, [i, p])
        queue.push(jj)
      }
    }
    const byWriter = new Map()
    for (const [j, [i, p]] of [...added.entries()].sort((a, b) => a[0] - b[0])) {
      const k = `${tests[i][1]}\u0001${p}`
      if (!byWriter.has(k)) byWriter.set(k, [])
      byWriter.get(k).push(j)
    }
    for (const [k, js] of byWriter) {
      const [w, p] = k.split('\u0001')
      addSafety(w, 'shared-file', `reads ${p}, which ${w} writes at baseline (data shared between test files)`, js)
    }
  }

  // ---- assemble
  const durOf = new Map()
  let totalS = 0
  const durs = B.durations || {}
  for (let i = 0; i < tests.length; i++) {
    const d = Number(durs[i] || 0)
    durOf.set(tests[i][1], (durOf.get(tests[i][1]) || 0) + d)
    totalS += d
  }
  // fallback for test files without a recorded duration (new files, crashed files, old
  // recordings): the mean recorded duration per test file; with no durations at all, 1 s per file
  const known = [...durOf.entries()].filter(([, d]) => d > 0)
  const meanS = known.length ? known.reduce((a, [, d]) => a + d, 0) / known.length : 1
  for (const p of allTestPaths) if (!(durOf.get(p) > 0)) { totalS += meanS - (durOf.get(p) || 0); durOf.set(p, meanS) }
  const timeOf = (paths) => paths.reduce((a, p) => a + (durOf.has(p) ? durOf.get(p) : meanS), 0)

  let selected, preciseOut, safetyOut
  const reasonsOut = []
  const groupsOut = []
  const pathsOf = (idxs) => [...new Set(idxs.map((i) => tests[i][1]))].sort(cmp)
  for (const g of groups) groupsOut.push({ reason: g.reason, rule: g.rule, path: g.path, unit: g.unit, detail: g.detail, tests: pathsOf(g.idxs) })
  for (const t of [...newTests].sort(cmp)) groupsOut.push({ reason: 'evidence', rule: 'test-file', path: t, unit: '', detail: 'new test file', tests: [t] })
  if (runAll) {
    const all = [...new Set([...allTestPaths, ...newTests])].sort(cmp)
    selected = all
    // evidence found for the other changed files stays "precise" even when everything is selected,
    // so a consumer that reviews only the safety part never drops a test that has evidence
    const pAll = new Set([...precise].map((i) => tests[i][1]))
    for (const t of newTests) pAll.add(t)
    preciseOut = all.filter((p) => pAll.has(p))
    safetyOut = all.filter((p) => !pAll.has(p))
    for (const r of reasons) reasonsOut.push({ path: r.path, rule: r.rule, detail: r.detail, added: 0 })
    if (reasonsOut.length) {
      const first = reasonsOut.findIndex((r) => runAllReasons.some((x) => x.path === r.path && x.rule === r.rule))
      reasonsOut[first >= 0 ? first : 0].added = safetyOut.length
    }
    for (const r of reasons) if (r.idxs.length) groupsOut.push({ reason: 'safety', rule: r.rule, path: r.path, unit: '', detail: r.detail, tests: pathsOf(r.idxs) })
  } else {
    const pPaths = new Set([...precise].map((i) => tests[i][1]))
    for (const t of newTests) pPaths.add(t)
    const sPaths = new Set()
    for (const r of reasons) {
      let added = 0
      for (const i of r.idxs) {
        const p = tests[i][1]
        if (!pPaths.has(p) && !sPaths.has(p)) { sPaths.add(p); added++ }
      }
      reasonsOut.push({ path: r.path, rule: r.rule, detail: r.detail, added })
      if (r.idxs.length) groupsOut.push({ reason: 'safety', rule: r.rule, path: r.path, unit: '', detail: r.detail, tests: pathsOf(r.idxs) })
    }
    preciseOut = [...pPaths].sort(cmp)
    safetyOut = [...sPaths].sort(cmp)
    selected = [...new Set([...preciseOut, ...safetyOut])].sort(cmp)
  }
  const selS = runAll ? totalS + newTests.size * meanS : timeOf(selected)
  const totS = totalS + newTests.size * meanS
  const r3 = (x) => Math.round(x * 1000) / 1000
  return {
    schema_version: SCHEMA_VERSION, engine: 'vitest', status: 'ok',
    base: { commit: recCommit, ref: ref || null },
    granularity: 'files', run_all: runAll,
    run_all_reasons: runAll ? runAllReasons : [],
    selected,
    groups: groupsOut,
    time: { selected_s: r3(selS), total_s: r3(totS), share: totS > 0 ? Math.round((selS / totS) * 10000) / 10000 : (selected.length ? 1 : 0) },
    changed: changedOut,
    precise: preciseOut, safety: safetyOut,
    safety_reasons: reasonsOut, load_level: nameNotes,
  }
}

/** main-process subprocesses that can run project code: not Vitest's own pool workers (they are
 *  the test workers we record), not the esbuild transform service, not git */
export function mainSpawns(B) {
  const VITEST_OWN = /[\\/]node_modules[\\/](?:(?:\.pnpm[\\/][^\\/]+[\\/]node_modules[\\/])?(?:vitest|tinypool|@vitest[\\/][^\\/]+)[\\/]|\.pnpm[\\/](?:vitest|tinypool|@vitest\+[^@\\/]+)@)/
  return ((B.main && B.main.spawned) || []).filter((s) => !(/^(Worker|fork) /.test(s) && VITEST_OWN.test(s)) &&
    !/\besbuild(\.exe)?\b.*--service=/.test(s) && !/^(spawn|spawnSync|execFile|execFileSync|exec|execSync) git\b/.test(s) &&
    // Vitest's own type checker (typecheck projects): runs no project code, and its result only
    // decides the type-check test files, which are selected by the type-checked program
    !isTypecheckSpawn(s, B.projects))
}

/** failed runtime test files of a recording made before engine 0.2 ("project::path" entries) */
function legacyFailed(B) {
  const idx = new Map(B.tests.map((t, i) => [`${t[0]}::${t[1]}`, i]))
  return (B.failed_test_files || []).map((f) => idx.get(f)).filter((i) => i != null)
}

/** documentation-like file named in a configuration file (Vite/Vitest config, its imports, package.json scripts) */
function referencedByConfig(arena, rel, B) {
  const base = path.posix.basename(rel)
  if (base.length < 4) return false
  const files = [...(B.config_files || [])]
  for (const f of files) {
    try {
      const txt = fs.readFileSync(path.join(arena, f), 'utf8')
      if (txt.includes(rel) || txt.includes(base)) return true
    } catch {}
  }
  return false
}

function retransformCheck(arena, B) {
  const cfg = B.config
  const wanted = {}
  const hashes = B.transform_hashes || {}
  let n = 0
  for (const [k, v] of Object.entries(hashes)) {
    wanted[k] = Object.keys(v.files).filter((f) => v.files[f] !== 'native').sort()
    n += wanted[k].length
  }
  // every loaded JS/TS module must have a recorded transform (or be executed natively)
  for (const [f, info] of Object.entries(B.files)) {
    if (!info.loaded.length || !JS_EXT.test(f) || /\.d\.[cm]?ts$/.test(f)) continue
    const known = Object.values(hashes).some((v) => v.files[f] !== undefined)
    if (!known) return { ok: false, reason: `no recorded transform for ${f}` }
  }
  if (!Object.keys(hashes).length) return { ok: false, reason: 'the recording has no transform hashes' }
  const runDir = path.resolve(arena, cfg.cwd || '.')
  const tmp = fs.mkdtempSync(path.join(process.env.TMPDIR || '/tmp', 'tia-vitest-rt-'))
  try {
    const reqFile = path.join(tmp, 'req.json')
    fs.writeFileSync(reqFile, JSON.stringify({ root: arena, runDir, vitestBin: cfg.vitest_bin, args: cfg.vitest_args, wanted }))
    const r = spawnSync(process.execPath, [path.join(HERE, 'retransform.mjs'), reqFile], {
      cwd: runDir, env: { ...process.env, ...cfg.env, TIA_VITEST_ROOT: arena }, encoding: 'utf8', maxBuffer: 1 << 30, timeout: 300000,
    })
    const line = (r.stdout || '').split('\n').reverse().find((l) => l.startsWith('TIA_RESULT '))
    if (!line) return { ok: false, reason: `re-transform produced no result (exit ${r.status}${r.error ? ', ' + r.error.message : ''}): ${(r.stderr || '').slice(-300)}` }
    let res
    try { res = JSON.parse(line.slice(11)) } catch (e) { return { ok: false, reason: `re-transform result unreadable: ${e.message}` } }
    if (res.fatal) return { ok: false, reason: `re-transform failed: ${res.fatal.slice(0, 300)}` }
    if (res.errors && res.errors.length) return { ok: false, reason: `re-transform errors: ${res.errors.slice(0, 3).join('; ')}` }
    const affected = new Map()
    for (const [k, v] of Object.entries(hashes)) {
      const got = res.hashes[k] || {}
      for (const f of wanted[k]) {
        if (got[f] == null || got[f] !== v.files[f]) {
          if (!affected.has(f)) affected.set(f, new Set())
          // test files of this project that loaded the module
          for (const i of (B.files[f] && B.files[f].loaded) || []) if (B.tests[i][0] === v.project) affected.get(f).add(i)
        }
      }
    }
    const out = new Map([...affected.entries()].sort((a, b) => cmp(a[0], b[0])).map(([f, s]) => [f, [...s].sort((a, b) => a - b)]))
    // computed dynamic imports are resolved at run time (not visible in the transform)
    const dyn = new Set()
    for (const f of B.dynamic_import_modules || []) for (const i of (B.files[f] && B.files[f].loaded) || []) dyn.add(i)
    return { ok: true, affected: out, checked: n, dynamicUsers: [...dyn].sort((a, b) => a - b) }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true })
  }
}

function lineOf(text, off) {
  let n = 1
  for (let i = 0; i < off && i < text.length; i++) if (text.charCodeAt(i) === 10) n++
  return n
}

const globCache = new Map()
function globPatterns(arena, rel) {
  if (globCache.has(rel)) return globCache.get(rel)
  const out = []
  try {
    const txt = fs.readFileSync(path.join(arena, rel), 'utf8')
    const re = /import\.meta\.glob(?:Eager)?\s*(?:<[^>]*>)?\s*\(\s*(\[[^\]]*\]|'[^']*'|"[^"]*"|`[^`]*`)/g
    let m
    while ((m = re.exec(txt))) {
      for (const s of m[1].matchAll(/'([^']*)'|"([^"]*)"|`([^`]*)`/g)) {
        const p = s[1] ?? s[2] ?? s[3]
        if (p && !p.startsWith('!')) out.push(p)
      }
    }
  } catch {}
  globCache.set(rel, out)
  return out
}

function refersTo(text, fromRel, targetRel) {
  // any string literal in `text` that resolves (relative or bare suffix) to targetRel
  const noExt = targetRel.replace(/\.[^./]+$/, '')
  const dir = path.posix.dirname(fromRel)
  for (const m of text.matchAll(/['"`]([^'"`\n]+)['"`]/g)) {
    const s = m[1]
    if (s.startsWith('.')) {
      const r = path.posix.normalize(path.posix.join(dir, s))
      if (r === targetRel || r === noExt || r.replace(/\.[^./]+$/, '') === noExt ||
          r + '/index' === noExt) return true
    } else if (s.length >= 3 && (targetRel === s || targetRel.endsWith('/' + s) || noExt.endsWith('/' + s))) {
      return true
    }
  }
  return false
}

// ---- tsconfig/jsconfig option classes. Options in EMIT_OR_TYPES_ONLY change either the code Vite
// emits (measured by the re-transform check) or only type checking; none of them changes how a
// module specifier is resolved. Any other changed option, a changed top-level key (`extends`,
// `include`, `files`, `references`, ...), an added/deleted file or an unparsable file counts as a
// possible resolution change.
const EMIT_OR_TYPES_ONLY = new Set([
  'target', 'lib', 'nolib', 'jsx', 'jsxfactory', 'jsxfragmentfactory', 'jsximportsource', 'usedefineforclassfields',
  'experimentaldecorators', 'emitdecoratormetadata', 'verbatimmodulesyntax', 'importsnotusedasvalues',
  'preservevalueimports', 'isolatedmodules', 'isolateddeclarations', 'esmoduleinterop', 'allowsyntheticdefaultimports',
  'skiplibcheck', 'declaration', 'declarationmap', 'declarationdir', 'emitdeclarationonly', 'sourcemap', 'inlinesourcemap',
  'inlinesources', 'sourceroot', 'maproot', 'outdir', 'outfile', 'noemit', 'noemitonerror', 'types', 'typeroots',
  'checkjs', 'maxnodemodulejsdepth', 'forceconsistentcasinginfilenames', 'strict', 'strictnullchecks',
  'strictfunctiontypes', 'strictbindcallapply', 'strictpropertyinitialization', 'strictbuiltiniteratorreturn',
  'noimplicitany', 'noimplicitthis', 'noimplicitreturns', 'noimplicitoverride', 'nounusedlocals', 'nounusedparameters',
  'nofallthroughcasesinswitch', 'exactoptionalpropertytypes', 'nouncheckedindexedaccess', 'nopropertyaccessfromindexsignature',
  'useunknownincatchvariables', 'alwaysstrict', 'allowunreachablecode', 'allowunusedlabels', 'removecomments',
  'incremental', 'tsbuildinfofile', 'composite', 'downleveliteration', 'importhelpers', 'nouncheckedsideeffectimports',
  'moduledetection', 'erasablesyntaxonly', 'stripinternal', 'newline', 'pretty', 'noerrortruncation', 'nocheck',
  'libreplacement', 'plugins', 'disablesizelimit', 'assumechangesonlyaffectdirectdependencies', 'listfiles',
  'listemittedfiles', 'diagnostics', 'extendeddiagnostics', 'explainfiles', 'traceresolution', 'generatecpuprofile',
])

function parseJsonc(buf) {
  if (!buf) return null
  const t = buf.toString('utf8')
  let out = ''
  let i = 0
  while (i < t.length) {
    const ch = t[i]
    if (ch === '"') {
      let j = i + 1
      while (j < t.length && t[j] !== '"') j += t[j] === '\\' ? 2 : 1
      out += t.slice(i, j + 1)
      i = j + 1
    } else if (ch === '/' && t[i + 1] === '/') {
      while (i < t.length && t[i] !== '\n') i++
    } else if (ch === '/' && t[i + 1] === '*') {
      const e = t.indexOf('*/', i + 2)
      i = e < 0 ? t.length : e + 2
    } else { out += ch; i++ }
  }
  try { return JSON.parse(out.replace(/,(\s*[}\]])/g, '$1')) } catch { return null }
}

export function tsResolutionMayChange(oldBuf, newBuf) {
  const a = parseJsonc(oldBuf)
  const b = parseJsonc(newBuf)
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return true
  const keys = new Set([...Object.keys(a), ...Object.keys(b)])
  for (const k of keys) {
    if (k === 'compilerOptions') continue
    if (JSON.stringify(a[k]) !== JSON.stringify(b[k])) return true
  }
  const ca = a.compilerOptions || {}
  const cb = b.compilerOptions || {}
  if (typeof ca !== 'object' || typeof cb !== 'object') return true
  for (const k of new Set([...Object.keys(ca), ...Object.keys(cb)])) {
    if (JSON.stringify(ca[k]) === JSON.stringify(cb[k])) continue
    if (!EMIT_OR_TYPES_ONLY.has(k.toLowerCase())) return true
  }
  return false
}
