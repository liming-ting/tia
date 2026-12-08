// Child process used by `select` when a TypeScript/JavaScript project configuration
// (tsconfig*.json / jsconfig*.json) changed: starts the project's own Vitest (configuration and
// plugins only, no test is run, no file is written) with the baseline's arguments and asks Vite
// to transform every module the tests loaded at baseline. The caller compares the result
// (code + resolved imports, see common.mjs transformHash) with the hashes recorded at baseline:
// a module whose transform differs is affected by the configuration change.
//
//   node retransform.mjs <request.json>     -> prints "TIA_RESULT <json>" on stdout
// request: {root, runDir, vitestBin, args, wanted: {"<project>|<env>": [rel, ...]}}
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { transformHash } from './common.mjs'

function findVitestPackage(runDir, root, bin) {
  const cands = []
  if (bin) {
    try { cands.push(path.dirname(fs.realpathSync(path.isAbsolute(bin) ? bin : path.join(runDir, bin)))) } catch {}
  }
  cands.push(path.join(runDir, 'node_modules', 'vitest'), path.join(root, 'node_modules', 'vitest'))
  for (let d of cands) {
    for (let i = 0; i < 4 && d; i++) {
      const pj = path.join(d, 'package.json')
      try {
        const j = JSON.parse(fs.readFileSync(pj, 'utf8'))
        if (j.name === 'vitest') return d
      } catch {}
      d = path.dirname(d)
    }
  }
  throw new Error('vitest package not found')
}

async function main() {
  const req = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'))
  const pkg = findVitestPackage(req.runDir, req.root, req.vitestBin)
  const pj = JSON.parse(fs.readFileSync(path.join(pkg, 'package.json'), 'utf8'))
  let nodeEntry = pj.exports && pj.exports['./node']
  if (nodeEntry && typeof nodeEntry === 'object') nodeEntry = nodeEntry.import || nodeEntry.default
  if (nodeEntry && typeof nodeEntry === 'object') nodeEntry = nodeEntry.default
  const vnode = await import(pathToFileURL(path.join(pkg, nodeEntry || 'dist/node.js')).href)
  const { options } = vnode.parseCLI(['vitest', 'run', ...(req.args || [])])
  const vitest = await vnode.createVitest('test', {
    ...options, watch: false, run: true, coverage: { enabled: false }, reporters: [], silent: true,
  }, {}, {})
  const out = {}
  const errors = []
  try {
    const projects = [...new Set([vitest.getRootProject(), ...vitest.projects])]
    const byName = new Map(projects.map((p) => [p.name || '', p]))
    for (const key of Object.keys(req.wanted).sort()) {
      const [pname, envName] = key.split('|')
      const proj = byName.get(pname)
      out[key] = {}
      if (!proj) { errors.push(`project ${pname} not found`); continue }
      const envs = proj.vite.environments
      const env = envs[envName] || envs.ssr
      for (const rel of req.wanted[key]) {
        const abs = path.join(req.root, rel)
        try {
          const tr = await env.transformRequest(abs)
          out[key][rel] = tr && tr.code != null ? transformHash(tr) : null
          if (process.env.TIA_DEBUG_DUMP && tr) fs.writeFileSync(path.join(process.env.TIA_DEBUG_DUMP, key.replace(/[|/]/g, '_') + '__' + rel.replace(/\//g, '_')), String(tr.code) + '\n----\n' + JSON.stringify([tr.deps, tr.dynamicDeps]))
        } catch (e) {
          out[key][rel] = null
          if (errors.length < 20) errors.push(`${key} ${rel}: ${String(e && e.message || e).slice(0, 200)}`)
        }
      }
    }
  } finally {
    await vitest.close().catch(() => {})
  }
  process.stdout.write('\nTIA_RESULT ' + JSON.stringify({ hashes: out, errors }) + '\n')
}

// stdout is a pipe (asynchronous in Node): exit only once the result has been flushed, or a
// result larger than the pipe buffer (64 KiB) arrives truncated
const exitAfterFlush = (code) => process.stdout.write('', () => process.exit(code))
main().then(() => exitAfterFlush(0), (e) => {
  process.stdout.write('\nTIA_RESULT ' + JSON.stringify({ fatal: String(e && e.stack || e).slice(0, 2000) }) + '\n')
  exitAfterFlush(1)
})
