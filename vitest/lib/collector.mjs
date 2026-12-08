// Main-process side of the coverage provider: receives the raw per-test-file data from the
// workers (onAfterSuiteRun), and at the end of the run (generateCoverage) turns it into the
// baseline written to $TIA_VITEST_OUT/raw-baseline.json:
//   * for every repository file that some test file loaded as a module: which test files loaded
//     it, and for JS/TS files which evidence units (function bodies, see units.mjs) each test
//     file executed. V8 offsets are mapped back to the original source with the transform's
//     source map (the same transform Vitest executed, taken from Vite's module graph);
//   * files read / directories listed through `fs` by each test file;
//   * test files that spawned subprocesses or worker threads (their coverage is incomplete);
//   * Vitest's own import graph (the one `vitest --changed` uses), per test file;
//   * the resolved configuration needed by `select` (projects, include/exclude globs, setup
//     files, config file dependencies, forceRerunTriggers).
import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import { execFileSync } from 'node:child_process'
import { decodedMappings, TraceMap } from '@jridgewell/trace-mapping'
import { computeUnits, flattenUnits, unitAt, JS_EXT } from './units.mjs'
import { takeMainRecord } from './provider.mjs'
import { transformHash } from './common.mjs'

const DEFAULT_PROJECT = '\u0000default'

function sha1(s) { return crypto.createHash('sha1').update(s).digest('hex') }
function lineStarts(text) {
  const out = [0]
  for (let i = 0; i < text.length; i++) if (text.charCodeAt(i) === 10) out.push(i + 1)
  return out
}

export class Collector {
  name = 'tia-vitest'

  initialize(ctx) {
    this.ctx = ctx
    this.items = []
    this.out = process.env.TIA_VITEST_OUT
    this.root = path.resolve(process.env.TIA_VITEST_ROOT || ctx.config.root)
    const opts = ctx._coverageOptions || ctx.config.coverage || {}
    this.options = { ...opts, provider: 'custom', reporter: [], reportsDirectory: path.join(this.out, 'unused') }
    // baseline only: instrumented code runs slower, so the configured test and hook timeouts are
    // multiplied (config key baseline_timeout_factor). A longer timeout can only let a test run
    // further, i.e. record more evidence, never less. Per-test timeouts written in the test code
    // (`it(name, fn, ms)`) are not changed.
    const factor = Number(process.env.TIA_VITEST_TIMEOUT_FACTOR || 1)
    this.timeoutFactor = factor
    if (factor > 1) {
      try {
        for (const p of new Set([ctx.getRootProject(), ...ctx.projects])) {
          const c = p.config
          if (typeof c.testTimeout === 'number' && c.testTimeout > 0) c.testTimeout = Math.round(c.testTimeout * factor)
          if (typeof c.hookTimeout === 'number' && c.hookTimeout > 0) c.hookTimeout = Math.round(c.hookTimeout * factor)
        }
      } catch {}
    }
  }
  resolveOptions() { return this.options }
  async clean() {}
  async onTestRunStart() {}
  async onTestFailure() {}
  onAfterSuiteRun(meta) {
    if (!meta || !meta.coverage) return
    this.items.push({
      project: meta.projectName || '',
      environment: meta.environment,
      testFiles: meta.testFiles,
      coverage: meta.coverage,
    })
  }
  async reportCoverage() {}

  rel(p) { return path.relative(this.root, p).split(path.sep).join('/') }

  async generateCoverage() {
    const t0 = Date.now()
    // what the main process read/wrote/spawned during the run (before our own reads below)
    const mainRec = takeMainRecord()
    const ctx = this.ctx
    fs.mkdirSync(this.out, { recursive: true })
    const warnings = []

    // ---------------------------------------------------------------- tests
    // testFiles reported by workers are relative to the project's root (which may differ from
    // the repository root for projects defined by their own config file)
    const projRoot = (project) => {
      try { return this.projectByName(project).config.root } catch { return this.root }
    }
    const testKey = (project, file) => `${project}\u0001${this.rel(path.resolve(projRoot(project), file))}`
    const testSet = new Set()
    for (const it of this.items) for (const f of it.testFiles) testSet.add(testKey(it.project, f))
    // files that never reported coverage (e.g. crashed while loading) still belong to the universe
    try {
      for (const f of ctx.state.getFiles()) testSet.add(testKey(f.projectName || '', f.filepath))
    } catch {}
    const reported = new Set()
    for (const it of this.items) for (const f of it.testFiles) reported.add(testKey(it.project, f))
    const tests = [...testSet].sort().map((k) => k.split('\u0001'))
    const testIdx = new Map(tests.map((t, i) => [t.join('\u0001'), i]))

    // ---------------------------------------------------------------- per test data
    const fileInfo = new Map() // rel -> {loaded:Set, ev:Map(unit->Set), read:Set}
    const dirs = new Map()
    const spawned = {}
    const getF = (rel) => {
      let f = fileInfo.get(rel)
      if (!f) { f = { loaded: new Set(), ev: new Map(), read: new Set(), nomap: new Set() }; fileInfo.set(rel, f) }
      return f
    }
    const fsRaw = new Map() // test index -> {reads, dirs, writes} (absolute paths, also outside the repo)
    const workerOf = new Map() // test index -> Set(pid:thread)
    const transforms = new Map() // project|env|path -> mapping info
    const unitCache = new Map()

    const getUnits = (abs) => {
      if (unitCache.has(abs)) return unitCache.get(abs)
      let r = null
      try {
        const text = fs.readFileSync(abs, 'utf8')
        const info = computeUnits(text, abs)
        r = { text, units: info.units.map((u) => ({ start: u.start, end: u.end, parent: u.parent })),
          segs: flattenUnits(info.units, text.length), ls: lineStarts(text) }
      } catch (e) {
        r = null
      }
      unitCache.set(abs, r)
      return r
    }

    const getTransform = async (project, env, abs, native) => {
      const key = `${project}\u0001${env}\u0001${native ? 'native' : 'vite'}\u0001${abs}`
      if (transforms.has(key)) return transforms.get(key)
      const U = getUnits(abs)
      let res = { ok: false, reason: 'no-units' }
      if (U) {
        try {
          if (native) {
            this.recordTransform(project, env, abs, null)
            // executed by Node as is: generated == original
            const gen = []
            const units = U.units
            for (const ls of U.ls) gen.push([ls, unitAt(U.segs, ls)])
            for (let i = 1; i < units.length; i++) gen.push([units[i].start + 1 < units[i].end ? units[i].start + 1 : units[i].start, i])
            gen.sort((a, b) => a[0] - b[0] || a[1] - b[1])
            res = { ok: true, segOff: Int32Array.from(gen.map((g) => g[0])), segUnit: Int32Array.from(gen.map((g) => g[1])) }
          } else {
            const proj = this.projectByName(project)
            const tr = await this.transformFile(proj, env, abs)
            if (tr && tr.code != null) this.recordTransform(project, env, abs, tr)
            if (!tr || tr.code == null) res = { ok: false, reason: 'no-transform' }
            else if (!tr.map || !tr.map.mappings) res = { ok: false, reason: 'no-sourcemap' }
            else res = this.buildSegments(tr, abs, U)
          }
        } catch (e) {
          res = { ok: false, reason: 'error: ' + String(e && e.message || e).slice(0, 200) }
        }
        if (res.ok) {
          const mapped = new Set(res.segUnit)
          res.unmapped = []
          for (let i = 1; i < U.units.length; i++) if (!mapped.has(i)) res.unmapped.push(i)
        } else {
          res.unmapped = U.units.map((_, i) => i).slice(1)
        }
      }
      transforms.set(key, res)
      return res
    }

    for (const it of this.items) {
      const tfile = it.testFiles[0]
      const ti = testIdx.get(testKey(it.project, tfile))
      if (ti == null) continue
      const tia = it.coverage.tia || {}
      for (const r of tia.reads || []) {
        const rr = this.rel(r)
        if (!rr.startsWith('..')) getF(rr).read.add(ti)
      }
      for (const d of tia.dirs || []) {
        const rd = this.rel(d)
        if (rd.startsWith('..')) continue
        if (!dirs.has(rd)) dirs.set(rd, new Set())
        dirs.get(rd).add(ti)
      }
      if (tia.spawned && tia.spawned.length) spawned[ti] = [...new Set(tia.spawned)].sort().slice(0, 10)
      const fsr = fsRaw.get(ti) || { reads: new Set(), dirs: new Set(), rdirs: new Set(), writes: new Set() }
      fsRaw.set(ti, fsr)
      for (const r of tia.reads || []) fsr.reads.add(r)
      for (const d of tia.dirs || []) fsr.dirs.add(d)
      for (const d of tia.rdirs || []) fsr.rdirs.add(d)
      for (const w of tia.writes || []) fsr.writes.add(w)
      if (tia.pid != null) {
        const wk = `${tia.pid}:${tia.thread}`
        if (!workerOf.has(ti)) workerOf.set(ti, new Set())
        workerOf.get(ti).add(wk)
      }

      // group entries by path
      const byPath = new Map()
      for (const e of it.coverage.result || []) {
        if (!e.path) continue
        if (!byPath.has(e.path)) byPath.set(e.path, [])
        byPath.get(e.path).push(e)
      }
      for (const [abs, entries] of byPath) {
        const loaded = entries.some((e) => e.functions && e.functions[0] && e.functions[0].ranges[0] &&
          e.functions[0].ranges[0].count > 0)
        if (!loaded) continue
        const rel = this.rel(abs)
        if (rel.startsWith('..')) continue
        const F = getF(rel)
        F.loaded.add(ti)
        if (!JS_EXT.test(abs) || /\.d\.[cm]?ts$/.test(abs)) continue
        for (const e of entries) {
          if (!(e.functions && e.functions[0] && e.functions[0].ranges[0] && e.functions[0].ranges[0].count > 0)) continue
          const native = !e.startOffset
          const T = await getTransform(it.project, it.environment, abs, native)
          if (!T) continue
          for (const u of T.unmapped || []) {
            F.nomap.add(u)
            addEv(F, u, ti)
          }
          if (!T.ok) continue
          const exec = executedUnits(e, T)
          for (const u of exec) addEv(F, u, ti)
        }
      }
    }
    let nTransformFail = 0
    const failReasons = {}
    // a module without function bodies (types only, constants) loses nothing without a source map
    for (const [k, v] of transforms) if (!v.ok && (v.unmapped || []).length) {
      nTransformFail++
      failReasons[v.reason] = (failReasons[v.reason] || 0) + 1
      if (nTransformFail <= 20) warnings.push(`no source mapping for ${k.split('\u0001').slice(0, 2).join('/')} ${this.rel(k.split('\u0001')[3])}: ${v.reason}`)
    }

    // ---------------------------------------------------------------- import graph (vitest --changed)
    const graph = new Map()
    this.edges = new Map() // module -> modules it imports (static + dynamic), from the same walk
    const tg0 = Date.now()
    for (let i = 0; i < tests.length; i++) {
      const [project, rel] = tests[i]
      const proj = this.projectByName(project)
      if (!proj) continue
      let deps
      try { deps = await this.testDependencies(proj, path.join(this.root, rel)) } catch (e) {
        warnings.push(`import graph failed for ${rel}: ${e && e.message}`)
        continue
      }
      for (const d of deps) {
        const rd = this.rel(d)
        if (rd.startsWith('..')) continue
        if (!graph.has(rd)) graph.set(rd, new Set())
        graph.get(rd).add(i)
      }
    }
    const graphSeconds = (Date.now() - tg0) / 1000

    // ---------------------------------------------------------------- data flowing between test files through the disk
    // A test file that reads (or lists, or checks) a path another test file wrote, created,
    // renamed or deleted may depend on code only the writer executed (a cache filled by one
    // file and used by another): record writer -> reader edges; `select` adds the readers
    // whenever a writer is selected.
    const flows = {}
    const testWrites = new Set()
    for (const [, r] of fsRaw) for (const w of r.writes) { const rw = this.rel(w); if (!rw.startsWith('..')) testWrites.add(rw) }
    // directories that hold files tracked by git at the base commit: they exist before any test
    // runs, whatever the test files write
    const trackedDirs = new Set()
    try {
      const out = execFileSync('git', ['-C', this.root, 'ls-files', '-z'], { encoding: 'utf8', maxBuffer: 1 << 30, stdio: ['ignore', 'pipe', 'ignore'] })
      for (const f of out.split('\0')) {
        if (!f) continue
        let d = path.posix.dirname(f)
        while (d !== '.' && d !== '/' && !trackedDirs.has(d)) { trackedDirs.add(d); d = path.posix.dirname(d) }
      }
    } catch {}
    {
      const writers = new Map() // abs path -> Set(ti)
      for (const [ti, r] of fsRaw) for (const w of r.writes) {
        if (!writers.has(w)) writers.set(w, new Set())
        writers.get(w).add(ti)
      }
      const wpaths = [...writers.keys()].sort()
      // Can a test file that read / checked (kind 'read'), listed ('dir') or recursively listed
      // ('rdir') path p see what another test file wrote at w?
      //  * w === p, or w is above p (a directory created / deleted above p): yes;
      //  * w is below p: for a recursive listing yes; for a plain listing or a check of p only if
      //    the entry of p on the way to w can have been created or deleted by the writer: a
      //    directory's entries (and its mtime) change only when its own entries change, and an
      //    entry that is a directory holding tracked files exists before the run whatever the
      //    writer does (deleting it would be recorded as a write of that entry itself).
      const sees = (p, kind, w) => {
        if (w === p || p.startsWith(w + path.sep)) return true
        if (!w.startsWith(p + path.sep)) return false
        if (kind === 'rdir') return true
        const rest = w.slice(p.length + 1)
        const k = rest.indexOf(path.sep)
        if (k < 0) return true // direct entry of p
        const entry = this.rel(p + path.sep + rest.slice(0, k))
        return entry.startsWith('..') || !trackedDirs.has(entry)
      }
      const under = (p, kind) => {
        const out = []
        for (const w of wpaths) if (sees(p, kind, w)) out.push(w)
        return out
      }
      for (const [tj, r] of fsRaw) {
        const hits = new Map()
        const probes = [...[...r.reads].map((p) => [p, 'read']), ...[...r.dirs].map((p) => [p, r.rdirs.has(p) ? 'rdir' : 'dir'])]
        for (const [p, kind] of probes) {
          for (const w of under(p, kind)) for (const ti of writers.get(w)) {
            if (ti === tj) continue
            if (!hits.has(ti)) hits.set(ti, w)
          }
        }
        for (const [ti, w] of hits) {
          if (!flows[ti]) flows[ti] = {}
          flows[ti][tj] = w.startsWith(this.root + path.sep) ? this.rel(w) : w
        }
      }
    }
    // test files that ran in the same worker (same process and thread) share module state
    // unless the pool re-evaluates modules per file (vm pools)
    const sharedWorkerProjects = new Set()
    {
      const byWorker = new Map()
      for (const [ti, ws] of workerOf) for (const w of ws) {
        const k = `${tests[ti][0]}\u0001${w}`
        if (!byWorker.has(k)) byWorker.set(k, new Set())
        byWorker.get(k).add(ti)
      }
      for (const [k, set] of byWorker) if (set.size > 1) sharedWorkerProjects.add(k.split('\u0001')[0])
    }

    // ---------------------------------------------------------------- durations (baseline run, per test file and project)
    const durations = {}
    try {
      for (const f of ctx.state.getFiles()) {
        const k = testKey(f.projectName || '', f.filepath)
        const i = testIdx.get(k)
        if (i == null) continue
        const d = (f.result && f.result.duration || 0) + (f.collectDuration || 0) + (f.setupDuration || 0) +
          (f.prepareDuration || 0) + (f.environmentLoad || 0)
        durations[i] = Math.round(d) / 1000
      }
    } catch {}

    // ---------------------------------------------------------------- main process (config, plugins, globalSetup, transforms)
    const main = { reads: [], writes: [], spawned: [] }
    for (const r of mainRec.reads) { const rr = this.rel(r); if (!rr.startsWith('..')) main.reads.push(rr) }
    for (const w of mainRec.writes) { const rw = this.rel(w); if (!rw.startsWith('..')) main.writes.push(rw) }
    main.reads = [...new Set(main.reads)].sort()
    main.writes = [...new Set(main.writes)].sort()
    main.spawned = [...new Set(mainRec.spawned)].sort().slice(0, 50)

    // ---------------------------------------------------------------- config
    const projects = []
    const configFiles = new Set()
    const allProjects = [...new Set([ctx.getRootProject(), ...ctx.projects])]
    for (const p of allProjects) {
      const c = p.config
      const name = p.name || ''
      try {
        for (const d of p.vite?.config?.configFileDependencies || []) configFiles.add(this.rel(path.resolve(d)))
        if (p.vite?.config?.configFile) configFiles.add(this.rel(p.vite.config.configFile))
      } catch {}
      const setup = [].concat(c.setupFiles || []).map((f) => this.rel(path.resolve(c.root, f)))
      const gsetup = [].concat(c.globalSetup || []).map((f) => this.rel(path.resolve(c.root, f)))
      for (const g of gsetup) configFiles.add(g)
      // modules imported by globalSetup run in the main process too: same treatment
      for (const g of gsetup) {
        try {
          for (const d of await this.testDependencies(p, path.join(this.root, g), false)) {
            const rd = this.rel(d)
            if (!rd.startsWith('..')) configFiles.add(rd)
          }
        } catch (e) { warnings.push(`globalSetup import graph failed for ${g}: ${e && e.message}`) }
      }
      projects.push({
        name,
        is_root: p === ctx.getRootProject(),
        root: this.rel(c.root) || '.',
        dir: c.dir ? this.rel(c.dir) || '.' : null,
        include: c.include || [],
        exclude: c.exclude || [],
        includeSource: c.includeSource || [],
        setupFiles: setup,
        globalSetup: gsetup,
        environment: c.environment,
        typecheck: !!(c.typecheck && c.typecheck.enabled),
        typecheck_config: c.typecheck && c.typecheck.enabled ? {
          checker: typeof c.typecheck.checker === 'string' ? c.typecheck.checker : String(c.typecheck.checker || 'tsc'),
          tsconfig: c.typecheck.tsconfig ? this.rel(path.resolve(c.root, c.typecheck.tsconfig)) : null,
          build: !!c.typecheck.build,
          allowJs: !!c.typecheck.allowJs,
          include: c.typecheck.include || [],
          exclude: c.typecheck.exclude || [],
          ignoreSourceErrors: !!c.typecheck.ignoreSourceErrors,
        } : null,
        isolate: c.isolate !== false,
        pool: c.pool || null,
        shared_workers: sharedWorkerProjects.has(name),
        browser: !!(c.browser && c.browser.enabled),
        snapshot_resolver: typeof c.resolveSnapshotPath === 'function',
      })
    }
    try {
      for (const d of ctx.vite?.config?.configFileDependencies || []) configFiles.add(this.rel(path.resolve(d)))
      if (ctx.vite?.config?.configFile) configFiles.add(this.rel(ctx.vite.config.configFile))
    } catch {}
    projects.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))

    // ---------------------------------------------------------------- write
    const files = {}
    for (const rel of [...fileInfo.keys()].sort()) {
      const F = fileInfo.get(rel)
      let h = null
      try { h = sha1(fs.readFileSync(path.join(this.root, rel))) } catch {}
      const ev = {}
      for (const u of [...F.ev.keys()].sort((a, b) => a - b)) ev[u] = [...F.ev.get(u)].sort((a, b) => a - b)
      files[rel] = {
        sha1: h,
        loaded: [...F.loaded].sort((a, b) => a - b),
        ev,
        nomap: [...F.nomap].sort((a, b) => a - b),
        read: [...F.read].sort((a, b) => a - b),
      }
    }
    const dirsOut = {}
    for (const d of [...dirs.keys()].sort()) dirsOut[d] = [...dirs.get(d)].sort((a, b) => a - b)
    const graphOut = {}
    for (const d of [...graph.keys()].sort()) graphOut[d] = [...graph.get(d)].sort((a, b) => a - b)
    const importsOut = {}
    const edgeRel = new Map()
    for (const [from, tos] of this.edges) {
      const rf = this.rel(from)
      if (rf.startsWith('..')) continue
      if (!edgeRel.has(rf)) edgeRel.set(rf, new Set())
      for (const t of tos) { const rt = this.rel(t); if (!rt.startsWith('..')) edgeRel.get(rf).add(rt) }
    }
    for (const k of [...edgeRel.keys()].sort()) importsOut[k] = [...edgeRel.get(k)].sort()
    // test files that failed during the baseline run. A runtime failure (failed or timed-out test,
    // failed hook, error while collecting) stops that test early: the code it would have run
    // afterwards is missing from the recording. Type-check failures do not shorten any recording.
    const failed = []
    const failedRuntime = new Set()
    const typecheckTests = new Set()
    const runtimeTests = new Set()
    const failStats = { tests: 0, timeouts: 0, files: 0 }
    try {
      for (const f of ctx.state.getFiles()) {
        const i = testIdx.get(testKey(f.projectName || '', f.filepath))
        const isTc = !!((f.meta && f.meta.typecheck) || f.pool === 'typescript')
        if (i != null) (isTc ? typecheckTests : runtimeTests).add(i)
        if (f.result && f.result.state === 'fail') {
          failed.push(`${f.projectName || ''}::${this.rel(f.filepath)}${isTc ? ' (typecheck)' : ''}`)
          if (!isTc && i != null) failedRuntime.add(i)
          if (!isTc) {
            failStats.files++
            const walk = (t) => {
              if (t.type === 'test' || t.type === 'custom') {
                if (t.result && t.result.state === 'fail') {
                  failStats.tests++
                  if ((t.result.errors || []).some((e) => /timed out/i.test(String(e && (e.message || e))))) failStats.timeouts++
                }
              }
              for (const c of t.tasks || []) walk(c)
            }
            walk(f)
          }
        }
      }
    } catch {}
    const out = {
      format: 'tia-vitest-raw/1',
      vitest_version: ctx.version,
      tests,
      spawned,
      // test files that should have run in a worker but reported no coverage (type-check-only
      // test files never run in a worker: their evidence is the type-checked program)
      no_coverage: tests.map((t, i) => (reported.has(t.join('\u0001')) || (typecheckTests.has(i) && !runtimeTests.has(i)) ? -1 : i)).filter((i) => i >= 0),
      typecheck_tests: [...typecheckTests].sort((a, b) => a - b),
      runtime_tests: [...runtimeTests].sort((a, b) => a - b),
      failed_runtime_tests: [...failedRuntime].sort((a, b) => a - b),
      fail_stats: failStats,
      timeout_factor: this.timeoutFactor,
      files,
      flows,
      test_writes: [...testWrites].sort(),
      durations,
      main,
      transform_hashes: this.transformHashes(),
      dirs: dirsOut,
      graph: graphOut,
      imports: importsOut,
      projects,
      config_files: [...configFiles].filter((f) => !f.startsWith('..') && !f.includes('node_modules/')).sort(),
      force_rerun_triggers: ctx.config.forceRerunTriggers || [],
      failed_test_files: failed.sort(),
      warnings,
      transform_failures: failReasons,
      stats: { items: this.items.length, transforms: transforms.size, transform_failures: nTransformFail,
        process_seconds: (Date.now() - t0) / 1000, graph_seconds: graphSeconds },
    }
    fs.writeFileSync(path.join(this.out, 'raw-baseline.json'), JSON.stringify(out))
    this.items = []
    return null
  }

  projectByName(name) {
    const ctx = this.ctx
    try {
      const p = ctx.getProjectByName(name || '')
      if (p) return p
    } catch {}
    return ctx.projects.find((p) => (p.name || '') === (name || '')) || ctx.getRootProject()
  }

  async transformFile(project, env, abs) {
    const envs = project.vite.environments
    const e = envs[env] || envs.ssr
    const mod = e.moduleGraph && (e.moduleGraph.getModuleById(abs))
    if (mod && mod.transformResult) return mod.transformResult
    return await e.transformRequest(abs)
  }

  buildSegments(tr, abs, U) {
    const map = typeof tr.map === 'string' ? JSON.parse(tr.map) : tr.map
    const sources = map.sources || []
    let srcIdx = -1
    if (sources.length === 1) srcIdx = 0
    else {
      const base = path.basename(abs)
      for (let i = 0; i < sources.length; i++) {
        const s = sources[i] || ''
        const cand = s.startsWith('file://') ? new URL(s).pathname : path.resolve(path.dirname(abs), s)
        if (cand === abs || (srcIdx < 0 && path.basename(s) === base)) srcIdx = i
      }
    }
    if (srcIdx < 0) return { ok: false, reason: 'source-not-in-map' }
    const sc = map.sourcesContent && map.sourcesContent[srcIdx]
    if (sc != null && sc !== U.text) return { ok: false, reason: 'sourcesContent-differs' }
    const decoded = decodedMappings(new TraceMap(map))
    const genLs = lineStarts(tr.code)
    const offs = []
    const unitsOf = []
    for (let gl = 0; gl < decoded.length; gl++) {
      const line = decoded[gl]
      const base = genLs[gl]
      if (base == null) break
      for (const seg of line) {
        if (seg.length < 4 || seg[1] !== srcIdx) continue
        const ol = seg[2]
        const oc = seg[3]
        if (ol >= U.ls.length) continue
        const oo = U.ls[ol] + oc
        offs.push(base + seg[0])
        unitsOf.push(unitAt(U.segs, oo))
      }
    }
    // sort by generated offset (mappings are already ordered per line)
    const order = offs.map((_, i) => i).sort((a, b) => offs[a] - offs[b] || unitsOf[a] - unitsOf[b])
    return { ok: true, segOff: Int32Array.from(order.map((i) => offs[i])), segUnit: Int32Array.from(order.map((i) => unitsOf[i])) }
  }

  recordTransform(project, env, abs, tr) {
    if (!this.thash) this.thash = new Map()
    const k = `${project}\u0001${env}`
    if (!this.thash.has(k)) this.thash.set(k, {})
    const r = this.rel(abs)
    if (r.startsWith('..')) return
    this.thash.get(k)[r] = tr ? transformHash(tr) : 'native'
    if (process.env.TIA_DEBUG_DUMP && tr) fs.writeFileSync(path.join(process.env.TIA_DEBUG_DUMP, 'B_' + k.replace(/\u0001/g, '_').replace(/[|/]/g, '_') + '__' + r.replace(/\//g, '_')), String(tr.code) + '\n----\n' + JSON.stringify([tr.deps, tr.dynamicDeps]))
  }

  transformHashes() {
    const out = {}
    for (const k of [...(this.thash || new Map()).keys()].sort()) {
      const [project, env] = k.split('\u0001')
      const m = this.thash.get(k)
      const files = {}
      for (const f of Object.keys(m).sort()) files[f] = m[f]
      out[k.replace('\u0001', '|')] = { project, env, files }
    }
    return out
  }

  // Vitest's import graph for one test file: same walk as `vitest --changed`
  // (transform deps + dynamic deps through the ssr environment, skipping node_modules).
  async testDependencies(project, file, recordEdges = true) {
    const deps = new Set()
    const env = project.vite.environments.ssr
    const add = async (fp) => {
      if (deps.has(fp)) return
      deps.add(fp)
      let tr
      try {
        tr = env.moduleGraph.getModuleById(fp)?.transformResult || await env.transformRequest(fp)
      } catch { tr = null }
      if (!tr) return
      const ds = [...(tr.deps || []), ...(tr.dynamicDeps || [])]
      for (const d of ds) {
        const fsPath = d.startsWith('/@fs/') ? d.slice(4) : path.join(project.config.root, d)
        if (!fsPath.includes('node_modules') && fs.existsSync(fsPath)) {
          if (this.edges && recordEdges) {
            if (!this.edges.has(fp)) this.edges.set(fp, new Set())
            this.edges.get(fp).add(fsPath)
          }
          if (!deps.has(fsPath)) await add(fsPath)
        }
      }
    }
    await add(file)
    deps.delete(file)
    return deps
  }
}

function addEv(F, u, ti) {
  let s = F.ev.get(u)
  if (!s) { s = new Set(); F.ev.set(u, s) }
  s.add(ti)
}

/** Units whose own generated code ran (innermost V8 range with count > 0). */
function executedUnits(entry, T) {
  const so = entry.startOffset || 0
  const ranges = []
  for (const fn of entry.functions) {
    for (const r of fn.ranges) ranges.push([r.startOffset - so, r.endOffset - so, r.count])
  }
  ranges.sort((a, b) => a[0] - b[0] || b[1] - a[1])
  const exec = new Set()
  const { segOff, segUnit } = T
  const stack = []
  let ri = 0
  for (let i = 0; i < segOff.length; i++) {
    const o = segOff[i]
    while (ri < ranges.length && ranges[ri][0] <= o) {
      const r = ranges[ri++]
      while (stack.length && stack[stack.length - 1][1] <= r[0]) stack.pop()
      stack.push(r)
    }
    while (stack.length && stack[stack.length - 1][1] <= o) stack.pop()
    if (stack.length && stack[stack.length - 1][2] > 0) exec.add(segUnit[i])
  }
  return exec
}
