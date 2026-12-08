// Coverage provider module for Vitest (`coverage.provider: 'custom'`).
//
// Worker side (startCoverage/takeCoverage/stopCoverage): collects raw V8 precise coverage
// per test file (Vitest calls takeCoverage after every test file), plus, for the same test file,
//   * files read / checked and directories listed through `fs` (inside the repository, and
//     outside it except installed packages and system directories: the latter are only used to
//     find data flowing between test files through the disk),
//   * files written, created, renamed or deleted through `fs` (anywhere except system dirs),
//   * in-repository files loaded by Node's own CommonJS loader (`require` of JSON/CJS files
//     outside Vite, which V8 coverage does not report for JSON),
//   * whether it spawned subprocesses / worker threads (its coverage is then incomplete).
// Main side (getProvider): returns the collector that turns the per-test-file raw data into
// the baseline (see collector.mjs). The collector is imported natively (not through Vite).
//
// Vitest is pointed at a one-line shim inside <arena>/node_modules/.tia-vitest/, so this file
// is loaded natively by Node (node_modules are externalized), never through Vite.
import inspector from 'node:inspector'
import { fileURLToPath } from 'node:url'
import fs from 'node:fs'
import path from 'node:path'
import childProcess from 'node:child_process'
import workerThreads from 'node:worker_threads'
import nodeModule from 'node:module'

const G = globalThis
const KEY = Symbol.for('tia-vitest.state')
function fresh() { return { reads: new Set(), dirs: new Set(), rdirs: new Set(), writes: new Set(), spawned: [] } }
function state() {
  if (!G[KEY]) G[KEY] = { session: null, enabled: false, rec: fresh(), patched: false }
  return G[KEY]
}

const ROOT = process.env.TIA_VITEST_ROOT ? path.resolve(process.env.TIA_VITEST_ROOT) : null
const SYSTEM = ['/proc/', '/sys/', '/dev/', '/usr/', '/etc/', '/lib/', '/lib64/', '/bin/', '/sbin/', '/run/']
// original fs functions (captured before patching) for our own existence checks
const origStat = fs.statSync
function existsQuiet(s) {
  try { return origStat(s, { throwIfNoEntry: false }) !== undefined } catch { return false }
}

function toPath(p) {
  if (p == null || typeof p === 'number') return null // file descriptor
  let s
  if (typeof p === 'string') s = p
  else if (p instanceof URL) s = fileURLToPath(p)
  else if (Buffer.isBuffer(p)) s = p.toString()
  else return null
  if (s.startsWith('file:')) s = fileURLToPath(s)
  return path.resolve(s)
}

/** kind: 'read' | 'dir' | 'rdir' (recursive listing) | 'write' */
export function classifyPath(s, kind) {
  if (!s) return false
  for (const sp of SYSTEM) if (s.startsWith(sp)) return false
  const inRepo = ROOT && (s === ROOT || s.startsWith(ROOT + path.sep))
  // installed packages: never part of a change; dot-directories inside node_modules (.cache,
  // .vite, ...) are shared state and are kept
  const nm = s.indexOf(`${path.sep}node_modules${path.sep}`)
  if (nm >= 0) {
    const rest = s.slice(nm + 14)
    if (!rest.startsWith('.') || rest.startsWith('.pnpm') || rest.startsWith('.bin')) return false
  }
  if (!inRepo && kind !== 'write' && s.includes(`${path.sep}.npm${path.sep}`)) return false
  return true
}

function record(kind, p) {
  try {
    const s = toPath(p)
    if (!classifyPath(s, kind)) return
    const r = state().rec
    if (kind === 'dir') r.dirs.add(s)
    else if (kind === 'rdir') { r.dirs.add(s); r.rdirs.add(s) }
    else if (kind === 'write') r.writes.add(s)
    else r.reads.add(s)
  } catch {}
}

const READ_FNS = ['readFileSync', 'readFile', 'existsSync', 'exists', 'statSync', 'stat', 'lstatSync', 'lstat',
  'accessSync', 'access', 'realpathSync', 'realpath', 'readlinkSync', 'readlink', 'createReadStream']
const DIR_FNS = ['readdirSync', 'readdir', 'opendirSync', 'opendir', 'watch', 'watchFile']
const GLOB_FNS = ['globSync', 'glob']
const WRITE_FNS = ['writeFileSync', 'writeFile', 'appendFileSync', 'appendFile', 'createWriteStream',
  'truncateSync', 'truncate', 'unlinkSync', 'unlink', 'rmSync', 'rm', 'rmdirSync', 'rmdir', 'mkdtempSync', 'mkdtemp',
  'utimesSync', 'utimes', 'symlinkSync', 'symlink', 'linkSync', 'link']
const PROMISE_READ = ['readFile', 'stat', 'lstat', 'access', 'realpath', 'readlink']
const PROMISE_DIR = ['readdir', 'opendir', 'watch']
const PROMISE_WRITE = ['writeFile', 'appendFile', 'truncate', 'unlink', 'rm', 'rmdir', 'mkdtemp', 'utimes', 'symlink', 'link']

function wrap(obj, name, fn) {
  const orig = obj[name]
  if (typeof orig !== 'function' || orig.__tia) return
  const w = function (...args) {
    fn(args)
    return orig.apply(this, args)
  }
  Object.defineProperties(w, Object.getOwnPropertyDescriptors(orig))
  w.__tia = true
  try { obj[name] = w } catch {}
}

function isWriteFlag(f) {
  if (f == null) return false
  if (typeof f === 'number') return (f & (fs.constants.O_WRONLY | fs.constants.O_RDWR | fs.constants.O_CREAT | fs.constants.O_TRUNC | fs.constants.O_APPEND)) !== 0
  return /[wa+]/.test(String(f))
}

// a listing with `recursive: true` depends on everything below the directory; a plain listing
// only on the directory's own entries (used to decide which writes another test file can see)
function recordListing(a) {
  const o = a[1]
  record(o && typeof o === 'object' && o.recursive ? 'rdir' : 'dir', a[0])
}
// fs.glob(pattern | patterns, { cwd }): a recursive listing of each pattern's static base directory
function recordGlob(a) {
  try {
    const o = a[1] && typeof a[1] === 'object' ? a[1] : {}
    let cwd = o.cwd != null ? toPath(o.cwd) : process.cwd()
    for (const pat of [].concat(a[0])) {
      if (typeof pat !== 'string') continue
      const parts = pat.split(/[\\/]/)
      const stat = []
      for (const part of parts) { if (/[*?[\]{}()!+@]/.test(part)) break; stat.push(part) }
      record('rdir', path.resolve(cwd || '.', stat.join('/') || '.'))
    }
  } catch {}
}

function patchFs(fsObj, promises) {
  for (const n of READ_FNS) wrap(fsObj, n, (a) => record('read', a[0]))
  for (const n of DIR_FNS) wrap(fsObj, n, recordListing)
  for (const n of GLOB_FNS) wrap(fsObj, n, recordGlob)
  for (const n of WRITE_FNS) wrap(fsObj, n, (a) => { record('write', n.startsWith('symlink') || n.startsWith('link') ? a[1] : a[0]) })
  // mkdir: only a directory that does not exist yet is a write (mkdir -p of an existing dir is a no-op)
  for (const n of ['mkdirSync', 'mkdir']) wrap(fsObj, n, (a) => { const s = toPath(a[0]); if (s && !existsQuiet(s)) record('write', s) })
  for (const n of ['openSync', 'open']) wrap(fsObj, n, (a) => record(isWriteFlag(a[1]) ? 'write' : 'read', a[0]))
  for (const n of ['renameSync', 'rename']) wrap(fsObj, n, (a) => { record('write', a[0]); record('write', a[1]) })
  for (const n of ['copyFileSync', 'copyFile']) wrap(fsObj, n, (a) => { record('read', a[0]); record('write', a[1]) })
  // a (recursive) copy reads everything below its source: recorded like a recursive listing
  for (const n of ['cpSync', 'cp']) wrap(fsObj, n, (a) => { record('read', a[0]); record('rdir', a[0]); record('write', a[1]) })
  if (promises) {
    for (const n of PROMISE_READ) wrap(promises, n, (a) => record('read', a[0]))
    for (const n of PROMISE_DIR) wrap(promises, n, recordListing)
    wrap(promises, 'glob', recordGlob)
    for (const n of PROMISE_WRITE) wrap(promises, n, (a) => record('write', n === 'symlink' || n === 'link' ? a[1] : a[0]))
    wrap(promises, 'mkdir', (a) => { const s = toPath(a[0]); if (s && !existsQuiet(s)) record('write', s) })
    wrap(promises, 'open', (a) => record(isWriteFlag(a[1]) ? 'write' : 'read', a[0]))
    wrap(promises, 'rename', (a) => { record('write', a[0]); record('write', a[1]) })
    wrap(promises, 'copyFile', (a) => { record('read', a[0]); record('write', a[1]) })
    wrap(promises, 'cp', (a) => { record('read', a[0]); record('rdir', a[0]); record('write', a[1]) })
  }
}

function markSpawn(what, args) {
  let detail = what
  try {
    const a0 = args[0]
    if (typeof a0 === 'string') detail += ' ' + a0.slice(0, 1000)
    else if (a0 instanceof URL) detail += ' ' + a0.href.slice(0, 1000)
    const a1 = args[1]
    if (Array.isArray(a1)) detail += ' ' + a1.map(String).join(' ').slice(0, state().main ? 2000 : 200)
  } catch {}
  state().rec.spawned.push(detail)
}

function patchSpawn() {
  for (const n of ['spawn', 'spawnSync', 'exec', 'execSync', 'execFile', 'execFileSync', 'fork']) {
    wrap(childProcess, n, (a) => markSpawn(n, a))
  }
  try {
    const OrigWorker = workerThreads.Worker
    if (OrigWorker && !OrigWorker.__tia) {
      class TiaWorker extends OrigWorker {
        constructor(...args) {
          markSpawn('Worker', args)
          super(...args)
        }
      }
      TiaWorker.__tia = true
      workerThreads.Worker = TiaWorker
    }
  } catch {}
}

function patchRequire() {
  // files loaded by Node's own CommonJS loader (JSON is invisible to V8 coverage)
  try {
    const M = nodeModule.Module || nodeModule
    const orig = M._resolveFilename
    if (typeof orig === 'function' && !orig.__tia) {
      const w = function (...args) {
        const r = orig.apply(this, args)
        if (typeof r === 'string' && path.isAbsolute(r)) record('read', r)
        return r
      }
      w.__tia = true
      M._resolveFilename = w
    }
  } catch {}
}

function patchOnce() {
  const st = state()
  if (st.patched) return
  st.patched = true
  patchFs(fs, fs.promises)
  patchSpawn()
  patchRequire()
  try { nodeModule.syncBuiltinESMExports() } catch {}
}

/** Main-process instrumentation (config plugins, globalSetup, transforms after the provider started). */
export function patchMainProcess() {
  patchOnce()
  const st = state()
  st.main = true
  return st
}
export function takeMainRecord() {
  const st = state()
  const r = st.rec
  st.rec = fresh()
  return r
}

function keepEntry(url) {
  if (!url) return null
  let p
  if (url.startsWith('file://')) {
    try { p = fileURLToPath(url.split('?')[0]) } catch { return null }
  } else if (url.startsWith('/')) {
    p = url.split('?')[0]
  } else return null
  if (p.includes('/node_modules/')) return null
  if (ROOT && !p.startsWith(ROOT + path.sep)) return null
  return p
}

const mod = {
  async startCoverage(opts) {
    const st = state()
    patchOnce()
    if (st.enabled && opts && opts.isolate === false) return
    if (!st.session) {
      st.session = new inspector.Session()
      st.session.connect()
    }
    if (!st.enabled) {
      await post(st.session, 'Profiler.enable')
      await post(st.session, 'Profiler.startPreciseCoverage', { callCount: true, detailed: true })
      st.enabled = true
    }
    st.rec = fresh()
  },
  async takeCoverage(options) {
    const st = state()
    const cov = await post(st.session, 'Profiler.takePreciseCoverage')
    const info = options && options.moduleExecutionInfo
    const result = []
    for (const entry of cov.result) {
      const p = keepEntry(entry.url)
      if (!p) continue
      let startOffset = 0
      if (info) {
        const e = info.get(p) || info.get(entry.url) || info.get(decodeURIComponent(p))
        if (e && e.startOffset) startOffset = e.startOffset
      }
      result.push({ url: entry.url, path: p, startOffset, functions: entry.functions })
    }
    const r = st.rec
    const out = {
      result,
      tia: {
        reads: [...r.reads].sort(),
        dirs: [...r.dirs].sort(),
        rdirs: [...r.rdirs].sort(),
        writes: [...r.writes].sort(),
        spawned: r.spawned.slice(0, 50),
        pid: process.pid,
        thread: workerThreads.threadId,
      },
    }
    st.rec = fresh()
    return out
  },
  async stopCoverage(opts) {
    const st = state()
    if (opts && opts.isolate === false) return
    if (st.enabled) {
      await post(st.session, 'Profiler.stopPreciseCoverage')
      await post(st.session, 'Profiler.disable')
      st.enabled = false
    }
  },
  async getProvider() {
    // main process: instrument fs/child_process from now on (globalSetup, plugins, transforms)
    patchMainProcess()
    // import natively (bypassing Vite's module runner)
    const m = await import('./collector.mjs')
    return new m.Collector()
  },
}

function post(session, method, params) {
  return new Promise((resolve, reject) => {
    session.post(method, params || {}, (err, res) => (err ? reject(err) : resolve(res)))
  })
}

export default mod
