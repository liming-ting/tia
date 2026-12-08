import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import { execFileSync } from 'node:child_process'

export function sha1(buf) { return crypto.createHash('sha1').update(buf).digest('hex') }

export function git(arena, args, opts = {}) {
  return execFileSync('git', ['-C', arena, ...args], { encoding: opts.encoding || 'utf8', maxBuffer: 1 << 30, stdio: ['ignore', 'pipe', 'pipe'] })
}

/** Read many blobs `HEAD:path` at once. Returns Map(path -> Buffer|null). */
export function headBlobs(arena, paths) { return blobsAt(arena, 'HEAD', paths) }

/** Read many blobs `<commit>:path` at once. Returns Map(path -> Buffer|null). */
export function blobsAt(arena, commit, paths) {
  const out = new Map()
  if (!paths.length) return out
  const input = paths.map((p) => `${commit}:${p}`).join('\n') + '\n'
  const buf = execFileSync('git', ['-C', arena, 'cat-file', '--batch'], { input, maxBuffer: 1 << 30 })
  let pos = 0
  for (const p of paths) {
    const nl = buf.indexOf(10, pos)
    const header = buf.subarray(pos, nl).toString()
    pos = nl + 1
    if (header.endsWith(' missing')) { out.set(p, null); continue }
    const size = parseInt(header.split(' ')[2], 10)
    out.set(p, buf.subarray(pos, pos + size))
    pos += size + 1
  }
  return out
}

/**
 * Working tree vs `commit` (default HEAD): [{path, status: 'M'|'A'|'D'}], renames reported as
 * D + A. Covers commits since `commit`, staged and unstaged changes; untracked (not ignored)
 * files count as added.
 */
export function changedFiles(arena, commit = 'HEAD') {
  const res = new Map()
  const out = git(arena, ['diff', commit, '--name-status', '--no-renames', '-z', '--no-ext-diff', '--'])
  const parts = out.split('\0').filter((x) => x !== '')
  for (let i = 0; i + 1 < parts.length; i += 2) {
    const st = parts[i][0]
    const p = parts[i + 1]
    res.set(p, st === 'A' ? 'A' : st === 'D' ? 'D' : 'M')
  }
  const un = git(arena, ['ls-files', '--others', '--exclude-standard', '-z']).split('\0').filter(Boolean)
  for (const p of un) res.set(p, 'A')
  return [...res.entries()].map(([p, status]) => ({ path: p, status })).sort((a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0))
}

/**
 * Fingerprint of the installed environment: package-manager state files in node_modules,
 * installed versions of every dependency declared by a tracked package.json, Node version.
 */
export function envFingerprint(arena) {
  const parts = []
  parts.push('node ' + process.version)
  for (const f of ['node_modules/.modules.yaml', 'node_modules/.pnpm/lock.yaml', 'node_modules/.package-lock.json',
    'node_modules/.yarn-state.yml', 'node_modules/.yarn-integrity', '.pnp.cjs']) {
    const p = path.join(arena, f)
    try {
      let txt = fs.readFileSync(p, 'utf8')
      if (f.endsWith('.modules.yaml')) txt = txt.replace(/^prunedAt:.*$/m, '') // timestamp
      parts.push(f + ' ' + sha1(txt))
    } catch {}
  }
  let manifests = []
  try {
    manifests = git(arena, ['ls-files', '-z', '--', 'package.json', '*/package.json']).split('\0').filter(Boolean)
  } catch {}
  for (const m of manifests.sort()) {
    let pkg
    try { pkg = JSON.parse(fs.readFileSync(path.join(arena, m), 'utf8')) } catch { continue }
    const dir = path.dirname(path.join(arena, m))
    const deps = { ...(pkg.dependencies || {}), ...(pkg.devDependencies || {}), ...(pkg.optionalDependencies || {}), ...(pkg.peerDependencies || {}) }
    for (const d of Object.keys(deps).sort()) {
      let v = 'missing'
      for (const base of [dir, arena]) {
        try {
          const pj = path.join(base, 'node_modules', d, 'package.json')
          const real = fs.realpathSync(pj)
          const j = JSON.parse(fs.readFileSync(real, 'utf8'))
          v = `${j.version} ${path.relative(arena, real).includes('node_modules') ? '' : 'ws'}`
          break
        } catch {}
      }
      parts.push(`${m} ${d} ${v}`)
    }
  }
  return { hash: sha1(parts.join('\n')), n: parts.length }
}

export function toPosix(p) { return p.split(path.sep).join('/') }

/** Hash of what Vite produced for a module: code plus the module ids it imports. */
export function transformHash(tr) {
  const deps = [...(tr.deps || [])].sort().join('\n') + '\u0000' + [...(tr.dynamicDeps || [])].sort().join('\n')
  return sha1(normalizeCode(tr.code) + '\u0000' + deps)
}

/** Transform output without the source-map comments Vite/Vitest append when serving the module. */
export function normalizeCode(code) {
  // `//# sourceMappingURL=`, `//# sourceMappingSource=`, `//# sourceURL=`, and metadata comments
  // such as Vitest 5.1's `//# vitestCache=` (absolute paths, cache keys): comments, no behaviour
  // Vite's SSR transform also emits the bindings of named imports as one line of
  // `const x = __vite_ssr_import_N__.default["x"];` declarations whose order follows the order in
  // which imports finished resolving (seen to vary between runs): sort such lines.
  return String(code).replace(/\n?\/\/# [A-Za-z]+=[^\n]*/g, '').replace(/\s+$/, '')
    .split('\n').map(sortSsrBindings).join('\n')
}

const SSR_BINDING = /const [\w$]+ = __vite_ssr_import_\d+__(?:\.[\w$]+|\["[^"\n]*"\])*;/g
function sortSsrBindings(line) {
  if (!line.startsWith('const ') || !line.includes('__vite_ssr_import_')) return line
  const parts = line.match(SSR_BINDING)
  if (!parts || parts.length < 2 || parts.join('') !== line) return line
  return [...parts].sort().join('')
}
