#!/usr/bin/env node
// tia-vitest: test impact analysis engine for Vitest (tia/CONTRACT.md).
//   tia-vitest baseline --arena DIR (--store DIR | --out BASEDIR) [--config FILE]
//   tia-vitest select   --arena DIR (--store DIR [--base REF] | --baseline BASEDIR) [--config FILE] [--json] [--no-seconds]
import { baseline } from '../lib/baseline.mjs'
import { select, SCHEMA_VERSION } from '../lib/select.mjs'

function parseArgs(argv) {
  const o = { _: [] }
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]
    if (a.startsWith('--')) {
      const eq = a.indexOf('=')
      const k = eq > 0 ? a.slice(2, eq) : a.slice(2)
      if (eq > 0) o[k] = a.slice(eq + 1)
      else if (['json', 'no-seconds', 'help'].includes(k)) o[k] = true
      else o[k] = argv[++i]
    } else o._.push(a)
  }
  return o
}

const USAGE = `usage:
  tia-vitest baseline --arena DIR (--store DIR | --out BASEDIR) [--config FILE]
  tia-vitest select   --arena DIR (--store DIR [--base REF] | --baseline BASEDIR) [--config FILE] [--json] [--no-seconds]`

async function main() {
  const [cmd, ...rest] = process.argv.slice(2)
  const a = parseArgs(rest)
  if (!cmd || a.help) { console.log(USAGE); return 0 }
  if (cmd === 'baseline') {
    if (!a.arena || !(a.out || a.store)) { console.error(USAGE); return 2 }
    const meta = await baseline({ arena: a.arena, out: a.out, store: a.store, config: a.config })
    console.log(JSON.stringify(meta, null, 1))
    return 0
  }
  if (cmd === 'select') {
    if (!a.arena || !(a.baseline || a.store)) { console.error(USAGE); return 2 }
    let res
    try {
      // --config is accepted for symmetry: the configuration used is the one recorded at baseline
      res = await select({ arena: a.arena, baseline: a.baseline, store: a.store, base: a.base })
    } catch (e) {
      res = { schema_version: SCHEMA_VERSION, engine: 'vitest', status: 'error', error: String(e && e.stack || e).slice(0, 4000),
        base: { commit: null, ref: a.base || null }, granularity: 'files', run_all: true, run_all_reasons: [], selected: [],
        groups: [], time: null, precise: [], safety: [], safety_reasons: [], changed: [] }
    }
    if (a['no-seconds']) delete res.seconds
    if (a.json || res.status !== 'ok') process.stdout.write(JSON.stringify(res) + '\n')
    else {
      console.log(`run_all=${res.run_all} selected=${res.selected.length} (precise ${res.precise.length}, safety ${res.safety.length}) time share ${res.time && res.time.share}`)
      for (const r of res.run_all_reasons) console.log(`  run_all ${r.rule.padEnd(14)} ${r.path}: ${r.detail}`)
      for (const c of res.changed) console.log(`  changed ${c.class.padEnd(8)} ${c.path}`)
      for (const r of res.safety_reasons) console.log(`  safety  ${r.rule.padEnd(14)} +${r.added} ${r.path}: ${r.detail}`)
      for (const f of res.selected) console.log(`  ${f}`)
    }
    return res.status === 'ok' ? 0 : 1
  }
  console.error(USAGE)
  return 2
}

// exit only once stdout has drained: a pipe takes large JSON in 64 KiB chunks, and
// process.exit() would cut it off
function finish(code) {
  process.exitCode = code
  process.stdout.write('', () => process.exit(code))
}
main().then(finish, (e) => { console.error(e && e.stack || e); finish(1) })
