// `baseline`: one instrumented full Vitest run at the clean base state.
import fs from 'node:fs'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { loadConfig } from './config.mjs'
import { git, envFingerprint, sha1 } from './common.mjs'
import { typecheckInfo } from './typecheck.mjs'
import { mainSpawns } from './select.mjs'

const HERE = path.dirname(fileURLToPath(import.meta.url))
export const ENGINE_VERSION = JSON.parse(fs.readFileSync(path.join(HERE, '..', 'package.json'), 'utf8')).version

export async function baseline({ arena, out, store, config }) {
  arena = path.resolve(arena)
  const cfg = loadConfig(config)
  const t0 = Date.now()
  const nodeMajor = parseInt(process.versions.node.split('.')[0], 10)
  if (nodeMajor < 20) throw new Error(`unsupported Node.js ${process.version}: tia-vitest needs Node.js >= 20`)
  const status0 = git(arena, ['status', '--porcelain', '--untracked-files=all'])
  if (status0.trim()) {
    throw new Error(`arena is not clean (baseline must be built at the base state):\n${status0.slice(0, 2000)}`)
  }
  const head = git(arena, ['rev-parse', 'HEAD']).trim()
  if (!out) {
    if (!store) throw new Error('baseline needs --store DIR (or --out DIR)')
    out = path.join(path.resolve(store), head)
  }
  out = path.resolve(out)
  fs.rmSync(out, { recursive: true, force: true })
  fs.mkdirSync(out, { recursive: true })

  const runDir = path.resolve(arena, cfg.cwd || '.')
  let bin = cfg.vitest_bin
  if (!path.isAbsolute(bin)) bin = fs.existsSync(path.join(runDir, bin)) ? path.join(runDir, bin) : path.join(arena, bin)
  // the shim must live in a node_modules directory Vitest externalizes: next to the run dir
  const shimBase = fs.existsSync(path.join(runDir, 'node_modules')) ? runDir : arena
  // shim inside node_modules: Vitest externalizes it, so our provider is loaded natively
  const shimDir = path.join(shimBase, 'node_modules', '.tia-vitest')
  fs.mkdirSync(shimDir, { recursive: true })
  const shim = path.join(shimDir, 'provider.mjs')
  fs.writeFileSync(shim, `export { default } from ${JSON.stringify(pathToFileURL(path.join(HERE, 'provider.mjs')).href)}\n`)
  const args = ['run', ...cfg.vitest_args,
    '--coverage.enabled=true', '--coverage.provider=custom', `--coverage.customProviderModule=${shim}`,
    '--coverage.reportOnFailure=true']
  const env = { ...process.env, ...cfg.env, TIA_VITEST_ROOT: arena, TIA_VITEST_OUT: out, TIA_VITEST_TIMEOUT_FACTOR: String(cfg.baseline_timeout_factor) }
  delete env.NODE_V8_COVERAGE
  const logFile = path.join(out, 'vitest.log')
  const tRun = Date.now()
  const r = spawnSync(bin, args, { cwd: runDir, env, encoding: 'utf8', maxBuffer: 1 << 30, timeout: cfg.baseline_timeout_s * 1000 })
  const runSeconds = (Date.now() - tRun) / 1000
  const timedOut = !!(r.error && /ETIMEDOUT/.test(String(r.error.code || r.error.message)))
  fs.writeFileSync(logFile, `$ ${bin} ${args.join(' ')}\n${r.stdout || ''}\n----- stderr -----\n${r.stderr || ''}\n`)
  try { fs.rmSync(shimDir, { recursive: true, force: true }) } catch {}

  const rawPath = path.join(out, 'raw-baseline.json')
  if (!fs.existsSync(rawPath)) {
    throw new Error(`baseline run produced no data (exit ${r.status}${r.error ? ', ' + r.error.message : ''}${timedOut ? `; killed after baseline_timeout_s = ${cfg.baseline_timeout_s} s, raise it in the config` : ''}); see ${logFile}`)
  }
  const raw = JSON.parse(fs.readFileSync(rawPath, 'utf8'))
  fs.rmSync(rawPath)
  const vmajor = parseInt(String(raw.vitest_version || '0').split('.')[0], 10)
  // Vitest 4 and 5 are the supported versions. Vitest 3 exposes the same coverage-provider and
  // reporter hooks and was used in Phase 1 (one development-set change runs on it), so it is kept
  // with a warning; anything older is refused.
  if (!(vmajor >= 3)) throw new Error(`unsupported Vitest ${raw.vitest_version}: tia-vitest needs Vitest >= 4 (3 is tolerated)`)
  if (!raw.tests || !raw.tests.length) throw new Error(`baseline run found no test files (exit ${r.status}); check cwd / vitest_args; see ${logFile}`)
  fs.rmSync(path.join(out, 'unused'), { recursive: true, force: true })

  const status1 = git(arena, ['status', '--porcelain', '--untracked-files=all'])
  const warnings = [...raw.warnings]
  if (vmajor < 4) warnings.push(`Vitest ${raw.vitest_version} is older than the supported versions (4, 5): recorded best effort`)
  if (status1.trim()) warnings.push(`the test run changed the tree:\n${status1.slice(0, 1000)}`)

  // files using import.meta.glob (a new file can enter a module through a glob pattern), and
  // test files that use module mocking (a new __mocks__ file can replace a module for them)
  const globUsers = []
  const mockUsers = new Set()
  const dynamicModules = []
  const MOCK_RE = /\b(?:vi|vitest)\s*\.\s*(?:mock|doMock|unmock|doUnmock|importMock|automock)\s*\(/
  for (const rel of Object.keys(raw.files)) {
    if (!/\.[cm]?[jt]sx?$/.test(rel)) continue
    try {
      const txt = fs.readFileSync(path.join(arena, rel), 'utf8')
      if (txt.includes('import.meta.glob')) globUsers.push(rel)
      if (MOCK_RE.test(txt)) for (const i of raw.files[rel].loaded) mockUsers.add(i)
      if (raw.files[rel].loaded.length && hasComputedImport(txt)) dynamicModules.push(rel)
    } catch {}
  }
  // files the tests loaded or read that are not tracked by git and were written during the
  // run (generated by globalSetup, a plugin or a subprocess): their content depends on code
  // the recording cannot see
  const tracked = new Set(git(arena, ['ls-files', '-z']).split('\0').filter(Boolean))
  const generated = []
  const testWrites = new Set(raw.test_writes || [])
  for (const rel of Object.keys(raw.files).sort()) {
    const F = raw.files[rel]
    if (!F.loaded.length && !F.read.length) continue
    if (tracked.has(rel) || rel.includes('node_modules/') || testWrites.has(rel)) continue
    try {
      const st = fs.statSync(path.join(arena, rel))
      if (st.isFile() && st.mtimeMs >= tRun - 1000) generated.push(rel)
    } catch {}
  }

  // type-check projects: the checked program and the closure of every type-check test file
  const typecheck = {}
  const tcTests = new Set(raw.typecheck_tests || [])
  const tTc = Date.now()
  for (const p of raw.projects || []) {
    if (!p.typecheck) continue
    const files = raw.tests.map((t, i) => [i, t]).filter(([i, t]) => t[0] === p.name && tcTests.has(i)).map(([i, t]) => [i, t[1]])
    if (!files.length) continue
    try { typecheck[p.name] = await typecheckInfo(arena, p, files, { deadline: Date.now() + 300000, tracked }) } catch (e) {
      typecheck[p.name] = { ok: false, reason: String(e && e.message || e).slice(0, 300) }
    }
    if (!typecheck[p.name].ok) warnings.push(`type-check project ${p.name || '(default)'}: ${typecheck[p.name].reason}; every change of a TypeScript/JavaScript/JSON file selects all its type-check test files`)
  }
  const typecheckSeconds = (Date.now() - tTc) / 1000

  const base = {
    format: 'tia-vitest-baseline/3',
    engine_version: ENGINE_VERSION,
    head,
    vitest_version: raw.vitest_version,
    node_version: process.version,
    config: cfg,
    env: envFingerprint(arena),
    vitest_exit_code: r.status,
    tests: raw.tests,
    spawned: raw.spawned,
    no_coverage: raw.no_coverage,
    projects: raw.projects,
    config_files: raw.config_files,
    force_rerun_triggers: raw.force_rerun_triggers,
    failed_test_files: raw.failed_test_files,
    failed_runtime_tests: raw.failed_runtime_tests || [],
    fail_stats: raw.fail_stats || null,
    timeout_factor: raw.timeout_factor || 1,
    typecheck_tests: raw.typecheck_tests || [],
    runtime_tests: raw.runtime_tests || [],
    typecheck_info: typecheck,
    glob_users: globUsers.sort(),
    mock_users: [...mockUsers].sort((a, b) => a - b),
    dynamic_import_modules: dynamicModules.sort(),
    generated,
    files: raw.files,
    flows: raw.flows || {},
    test_writes: raw.test_writes || [],
    durations: raw.durations || {},
    main: raw.main || { reads: [], writes: [], spawned: [] },
    transform_hashes: raw.transform_hashes || {},
    dirs: raw.dirs,
    graph: raw.graph,
    imports: raw.imports,
    warnings,
    stats: raw.stats,
  }
  const json = JSON.stringify(base)
  fs.writeFileSync(path.join(out, 'baseline.json'), json)
  const meta = {
    seconds: (Date.now() - t0) / 1000,
    vitest_seconds: runSeconds,
    process_seconds: raw.stats.process_seconds,
    graph_seconds: raw.stats.graph_seconds,
    typecheck_seconds: typecheckSeconds,
    size_bytes: Buffer.byteLength(json),
    sha1: sha1(json),
    n_tests: raw.tests.length,
    n_files: Object.keys(raw.files).length,
    failed_test_files: raw.failed_test_files,
    fail_stats: raw.fail_stats || null,
    vitest_exit_code: r.status,
    warnings: warnings.slice(0, 50),
    commit: head,
    engine_version: ENGINE_VERSION,
    dir: out,
    suite_seconds: Math.round(Object.values(raw.durations || {}).reduce((a, b) => a + b, 0) * 1000) / 1000,
  }
  meta.console_warnings = consoleWarnings(base, meta, out, raw)
  fs.writeFileSync(path.join(out, 'meta.json'), JSON.stringify(meta, null, 1))
  for (const w of meta.console_warnings) process.stderr.write(`tia-vitest: WARNING: ${w}\n`)
  return meta
}

/** Warnings that change what `select` will answer, printed on the console after the baseline. */
function consoleWarnings(B, meta, out, raw) {
  const w = []
  const metaFile = path.join(out, 'meta.json')
  const logFile = path.join(out, 'vitest.log')
  const failedRt = B.failed_runtime_tests || []
  if (failedRt.length) {
    const st = B.fail_stats || {}
    w.push(`${failedRt.length} test file(s) failed during the baseline run (${st.tests || '?'} failed test(s), ${st.timeouts || 0} of them timeouts). ` +
      `Their recording stops at the failure, so every later change selects them (rule baseline-failed). ` +
      `List: "failed_test_files" in ${metaFile}; Vitest output: ${logFile}. ` +
      `If they pass in the plain run, the instrumentation made them slower: raise baseline_timeout_factor (now ${B.config.baseline_timeout_factor}; per-test timeouts written in the test code are not scaled) and rebuild the baseline.`)
  }
  const tcFailed = (B.failed_test_files || []).filter((f) => f.endsWith(' (typecheck)'))
  if (tcFailed.length) w.push(`${tcFailed.length} type-check test file(s) reported type errors during the baseline run (see ${logFile}); their selection is not affected.`)
  if (meta.vitest_exit_code !== 0 && !(B.failed_test_files || []).length) {
    w.push(`Vitest exited with code ${meta.vitest_exit_code} although no test file failed (unhandled errors or type errors outside the test files?); see ${logFile}.`)
  }
  const noCov = B.no_coverage || []
  if (noCov.length) w.push(`${noCov.length} test file(s) reported no coverage (crashed before reporting?): every later change selects them (rule uncovered). See ${logFile}.`)
  const spawns = mainSpawns(B)
  if (spawns.length) w.push(`the main process (globalSetup, plugins) started programs during the run, so every change selects every test file (rule global-subprocess): ${spawns.slice(0, 3).map((s) => s.slice(0, 160)).join(' | ')}`)
  const nonIso = (B.projects || []).filter((p) => !/^vm/.test(p.pool || '') && (p.isolate === false || p.shared_workers)).map((p) => p.name || '(default)')
  if (nonIso.length) w.push(`project(s) without isolation: ${nonIso.join(', ')}. A change that reaches any test file of such a project selects the whole project (rule non-isolated).`)
  const spawners = Object.keys(B.spawned || {}).length
  if (spawners) w.push(`${spawners} test file(s) started subprocesses or worker threads: their coverage is incomplete, so every change selects them (rule subprocess). List: "spawned" in ${path.join(out, 'baseline.json')}.`)
  if (raw.stats && raw.stats.transform_failures) w.push(`${raw.stats.transform_failures} module transform(s) had no usable source map: their changes select every test file that loaded them (details in ${metaFile}).`)
  for (const x of B.warnings || []) if (/^type-check project|^the test run changed the tree|older than the supported/.test(x)) w.push(x)
  return w
}

/** `import(x)` / `require(x)` whose argument is not a plain string literal (resolved at run time). */
export function hasComputedImport(txt) {
  const re = /\b(import|require)\s*\(\s*/g
  let m
  while ((m = re.exec(txt))) {
    const i = re.lastIndex
    const ch = txt[i]
    if (ch === "'" || ch === '"') {
      const j = txt.indexOf(ch, i + 1)
      if (j > 0 && /^\s*[,)]/.test(txt.slice(j + 1, j + 20))) continue
      return true
    }
    if (ch === '`') {
      const j = txt.indexOf('`', i + 1)
      if (j > 0 && !txt.slice(i, j).includes('${') && /^\s*[,)]/.test(txt.slice(j + 1, j + 20))) continue
      return true
    }
    if (ch === ')') continue // import() in a type position / empty call
    return true
  }
  return false
}
