#!/usr/bin/env node
// Self-test: builds baselines of the toy workspaces (test/toy, test/toy2, test/toy3) with
// Vitest 4 and Vitest 5 (installed in test/deps-v4 and test/deps-v5) and checks `select` for one
// case per rule, the contract fields, the commit-keyed store, --base and determinism.
//   node test/run-selftest.mjs [v4] [v5] [--suite toy|toy-noisolate|toy2|toy3|store]
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { baseline } from '../lib/baseline.mjs'
import { select, tsResolutionMayChange } from '../lib/select.mjs'
import { normalizeCode } from '../lib/common.mjs'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const BIN = path.join(HERE, '..', 'bin', 'tia-vitest.mjs')

// ------------------------------------------------------------------ toy (rules of Phase 1)
const ALL4 = ['test/add.test.ts', 'test/counter.test.ts', 'test/greet.test.ts', 'test/mul.test.ts']
const TOY = [
  { name: 'function body', edit: { 'src/math.ts': (s) => s.replace('return a + b + OFFSET', 'return b + a + OFFSET') },
    selected: ['test/add.test.ts'], precise: ['test/add.test.ts'], groups: [['evidence', 'executed-unit', 'src/math.ts']] },
  { name: 'function body with an unexecuted branch', edit: { 'src/math.ts': (s) => s.replace('return a * b', 'return a * b * 1') },
    selected: ['test/mul.test.ts'], precise: ['test/mul.test.ts'] },
  { name: 'class field initialiser', edit: { 'src/math.ts': (s) => s.replace('count = 10', 'count = 11') },
    selected: ['test/counter.test.ts'], precise: ['test/counter.test.ts'] },
  { name: 'top-level constant (name-level: users of RATES only)', edit: { 'src/math.ts': (s) => s.replace('high: 3', 'high: 4') },
    selected: ['test/mul.test.ts'], precise: ['test/mul.test.ts'], groups: [['evidence', 'name-level', 'src/math.ts']] },
  { name: 'top-level constant used in a function', edit: { 'src/math.ts': (s) => s.replace('const OFFSET = 0', 'const OFFSET = 1') },
    selected: ['test/add.test.ts'], precise: ['test/add.test.ts'] },
  { name: 'top-level side-effect statement', edit: { 'src/math.ts': (s) => s.replace('|| 0) + 1', '|| 0) + 2') },
    selected: ALL4, precise: ALL4, groups: [['evidence', 'loaded', 'src/math.ts']] },
  { name: 'import specifier change (name-level)', edit: { 'src/math.ts': (s) => s.replace("import { never } from './rare'", "import { never as never2 } from './rare'\nconst never = () => 0") },
    selected: ['test/mul.test.ts'] },
  { name: 'barrel re-export used by a test', edit: { 'src/index.ts': (s) => s.replace('export { greet }', 'export { greet as hello }') },
    selected: ['test/greet.test.ts'], precise: ['test/greet.test.ts'] },
  { name: 'barrel re-export nobody imports (name-level: no user)', edit: { 'src/index.ts': (s) => s.replace('add, mul, RATES', 'add, mul') },
    selected: [] },
  { name: 'type-only change', edit: { 'src/types.ts': (s) => s.replace('= number', '= number | bigint'),
    'src/math.ts': (s) => s.replace('(a: number, b: number): number {\n  return a + b', '(a: number, b: number): any {\n  return a + b') },
    selected: [], classes: { 'src/types.ts': 'noop', 'src/math.ts': 'noop' } },
  { name: 'comment-only change', edit: { 'src/math.ts': (s) => s.replace('export function add', '// adds\nexport function add') },
    selected: [], classes: { 'src/math.ts': 'noop' } },
  { name: 'uncovered code (safety net: Vitest import graph)', edit: { 'src/rare.ts': (s) => s.replace('return -1', 'return -2') },
    selected: ALL4, precise: [], safety: ALL4, rules: ['uncovered'], groups: [['safety', 'uncovered', 'src/rare.ts']] },
  { name: 'JSON import', edit: { 'src/messages.json': (s) => s.replace('Hello', 'Hi') },
    selected: ['test/greet.test.ts'], precise: ['test/greet.test.ts'] },
  { name: 'fixture read through fs', edit: { 'fixtures/data.txt': () => 'forty-three\n' },
    selected: ['test/data.test.ts'], precise: ['test/data.test.ts'], groups: [['evidence', 'data-read', 'fixtures/data.txt']] },
  { name: 'snapshot file', edit: { 'test/__snapshots__/snap.test.ts.snap': (s) => s.replace('"a": 1', '"a": 2') },
    selected: ['test/snap.test.ts'], precise: ['test/snap.test.ts'] },
  { name: 'config file', edit: { 'vitest.config.ts': (s) => s.replace('include:', 'testTimeout: 9000,\n    include:') },
    run_all: true, runAllRules: ['global-config'] },
  { name: 'docs file', edit: { 'README.md': () => '# toy\n' }, selected: [], classes: { 'README.md': 'ignored' } },
  { name: 'CI workflow file', edit: { '.github/workflows/ci.yml': () => 'on: push\n' }, selected: [], classes: { '.github/workflows/ci.yml': 'ignored' } },
  { name: 'new source file nobody imports', edit: { 'src/extra.ts': () => 'export const x = 1\n' },
    selected: [], rules: ['new-file'] },
  { name: 'new source file imported by a changed file', edit: { 'src/extra.ts': () => 'export const x = 1\n',
    'src/greet.ts': (s) => s.replace("import messages from './messages.json'", "import messages from './messages.json'\nimport { x } from './extra'\nconsole.log(x)") },
    selected: ['test/greet.test.ts'] },
  { name: 'new test file', edit: { 'test/extra.test.ts': () => "import { test } from 'vitest'\ntest('x', () => {})\n" },
    selected: ['test/extra.test.ts'], precise: ['test/extra.test.ts'] },
  { name: 'test file', edit: { 'test/mul.test.ts': (s) => s.replace('mul(2, 3)).toBe(6)', 'mul(2, 4)).toBe(8)') },
    selected: ['test/mul.test.ts'], precise: ['test/mul.test.ts'] },
  { name: 'deleted module', del: ['src/rare.ts'], selected: ALL4 },
  { name: 'new unreferenced data file', edit: { 'fixtures/other.bin': () => 'x' }, run_all: true, runAllRules: ['new-file'] },
]

// --no-isolate on the command line: every test file of the project shares module state
const TOY_NOISO = [
  { name: '--no-isolate: function body widens to the whole project', edit: { 'src/math.ts': (s) => s.replace('return a + b + OFFSET', 'return b + a + OFFSET') },
    include: [...ALL4, 'test/data.test.ts', 'test/snap.test.ts'], rules: ['non-isolated'] },
]

// ------------------------------------------------------------------ toy2 (Phase 2: evidence attributed to the wrong test file, contract)
const T2 = (f) => `iso/${f}.test.ts`
const TOY2 = [
  { name: 'cache filled by one test file and read by another (shared-file)', edit: { 'iso/src/compute.ts': (s) => s.replace('s += i', 's += i * 1') },
    include: [T2('cache-writer'), T2('cache-reader')], exclude: [T2('plain'), 'shared/a.test.ts'], rules: ['shared-file'] },
  { name: 'module imported by globalSetup', edit: { 'setup/global-helper.ts': (s) => s.replace("'hello'", "'hi'") },
    run_all: true, runAllRules: ['global-config'] },
  { name: 'module imported by a setup file (per test file evidence)', edit: { 'setup/each-helper.ts': (s) => s.replace('7', '8') },
    include: [T2('klass'), T2('plain')], exclude: ['shared/a.test.ts', 'vm/add.test.ts', 'dom/el.test.ts'] },
  { name: 'new __mocks__ file replaces an automocked module', edit: { 'iso/src/__mocks__/api.ts': () => 'export function fetchValue() { return 5 }\n' },
    include: [T2('mock')], rules: ['mock-file'] },
  { name: 'in-source test file', edit: { 'iso/src/insrc.ts': (s) => s.replace('n * 3', 'n * 3 + 0') },
    include: ['iso/src/insrc.ts'], exclude: [T2('plain')] },
  { name: 'new in-source test file', edit: { 'iso/src/insrc2.ts': () => "export const q = 1\nif (import.meta.vitest) { const { test } = import.meta.vitest; test('q', () => {}) }\n" },
    include: ['iso/src/insrc2.ts'], classes: { 'iso/src/insrc2.ts': 'test' } },
  { name: 'new source file under includeSource without in-source tests', edit: { 'iso/src/other.ts': () => 'export const o = 1\n' },
    exclude: ['iso/src/other.ts'], classes: { 'iso/src/other.ts': 'source' }, rules: ['new-file'] },
  { name: 'new file matched by import.meta.glob', edit: { 'iso/src/plugins/b.ts': () => "export const name = 'b'\n" },
    include: [T2('registry')], exclude: [T2('plain')] },
  { name: 'module reachable only through a computed dynamic import, not loaded at baseline', edit: { 'iso/src/locales/fr.ts': (s) => s.replace('bonjour', 'salut') },
    exclude: [T2('plain')] },
  { name: 'JSON file loaded by Node\'s own require', edit: { 'data/conf-data.json': (s) => s.replace('3', '4') },
    include: [T2('conf')], exclude: [T2('plain')], run_all: false },
  { name: 'module of an isolate:false project', edit: { 'shared/state.ts': (s) => s.replace("registry.push('boot')", "registry.push('boot2')") },
    include: ['shared/a.test.ts', 'shared/b.test.ts'], exclude: [T2('plain')], rules: ['non-isolated'] },
  { name: 'vmThreads pool: per-file evidence', edit: { 'vm/v.ts': (s) => s.replace('return a - b', 'return a - b - 0') },
    include: ['vm/sub.test.ts'], exclude: ['vm/add.test.ts'] },
  { name: 'happy-dom environment', edit: { 'dom/el.ts': (s) => s.replace("'x'", "'y'") },
    include: ['dom/el.test.ts'], exclude: [T2('plain')] },
  { name: 'data file read by a plugin in the main process', edit: { 'data/banner.txt': () => 'other banner\n' },
    run_all: true, runAllRules: ['main-process-read'] },
  { name: 'documentation file nobody reads', edit: { 'data/notes.md': () => '# changed\n' }, selected: [] },
  { name: 'tsconfig: option that changes no emitted code (strict)', edit: { 'tsconfig.json': (s) => s.replace('"strict": true', '"strict": false') },
    run_all: false, include: [T2('tsconfig-reader')], exclude: [T2('klass'), T2('plain'), T2('i18n'), 'iso/view.test.tsx'] },
  { name: 'tsconfig: module-resolution option (computed dynamic imports resolve at run time)', edit: { 'tsconfig.json': (s) => s.replace('"moduleResolution": "bundler",', '"moduleResolution": "bundler",\n    "baseUrl": ".",') },
    run_all: false, include: [T2('i18n'), T2('tsconfig-reader')], exclude: [T2('klass'), T2('plain'), 'iso/view.test.tsx'], rules: ['tsconfig-dynamic-import'] },
  { name: 'tsconfig: class field semantics', edit: { 'tsconfig.json': (s) => s.replace('"useDefineForClassFields": true', '"useDefineForClassFields": false') },
    run_all: false, include: [T2('klass'), T2('tsconfig-reader')], exclude: [T2('plain'), 'iso/view.test.tsx'], rules: ['tsconfig-emit'] },
  { name: 'tsconfig: JSX runtime', edit: { 'tsconfig.json': (s) => s.replace('"jsxFactory": "h"', '"jsxFactory": "createEl"') },
    run_all: false, include: ['iso/view.test.tsx'], exclude: [T2('plain'), T2('klass')], rules: ['tsconfig-emit'] },
  { name: 'code run only in a child process', edit: { 'iso/src/cli.mjs': (s) => s.replace('6 * 7', '6 * 7 + 0') },
    include: [T2('spawn')], exclude: [T2('plain')] },
]

const TOY3 = [
  { name: 'globalSetup spawns a generator: any source change selects everything', edit: { 'src/util.ts': (s) => s.replace('toUpperCase()', 'toUpperCase() + ""') },
    include: ['test/gen.test.ts', 'test/util.test.ts'], rules: ['global-subprocess'] },
  { name: 'generator input nobody read in a test worker', edit: { 'gen-src/value.txt': () => 'other\n' }, run_all: true },
]

// ------------------------------------------------------------------ toy4 (Phase 3: type-check test files, failures during the
// baseline run, timeout factor, data shared through the disk below tracked directories)
const TC = ['test/greet.test-d.ts', 'test/shapes.test-d.ts', 'test/units.test-d.ts']
const RT4 = ['test/shapes.test.ts', 'test/units.test.ts', 'test/slow.test.ts', 'test/env-fail.test.ts', 'test/writer.test.ts', 'test/list-top.test.ts', 'test/list-sub.test.ts', 'test/list-deep.test.ts']
const TOY4 = [
  { name: 'type-only change: the type-check test files whose program closure contains the module or build output, and the global safety rules (no runtime loader)', edit: { 'src/shapes.ts': (s) => s.replace("r: number }", "r: number; label?: string }") },
    selected: ['test/shapes.test-d.ts', 'test/greet.test-d.ts', 'test/env-fail.test.ts'], classes: { 'src/shapes.ts': 'noop' }, rules: ['typecheck-closure', 'typecheck-derived', 'baseline-failed'], norules: ['global-subprocess'] },
  { name: 'runtime change: executed-by + type-check closure; typecheck subprocess is not global-subprocess', edit: { 'src/units.ts': (s) => s.replace('x * 100', 'x * 100 + 0') },
    include: ['test/units.test.ts', 'test/writer.test.ts', 'test/units.test-d.ts', 'test/env-fail.test.ts'], exclude: ['test/shapes.test.ts', 'test/shapes.test-d.ts', 'test/slow.test.ts'],
    rules: ['typecheck-closure', 'baseline-failed'], norules: ['global-subprocess', 'non-isolated'] },
  { name: 'shared file below a tracked directory: plain listing of the parent is not a reader, listing of the new entry and recursive listing are', edit: { 'src/units.ts': (s) => s.replace('x * 100', 'x * 100 + 0') },
    include: ['test/list-sub.test.ts', 'test/list-deep.test.ts'], exclude: ['test/list-top.test.ts'], rules: ['shared-file'] },
  { name: 'global declaration file: every type-check test file, no runtime test', edit: { 'types/globals.d.ts': (s) => s.replace('string', 'number') },
    include: TC, exclude: ['test/shapes.test.ts', 'test/units.test.ts', 'test/writer.test.ts'], rules: ['typecheck-program'] },
  { name: 'module in the checked program that no type-check test file imports (source errors)', edit: { 'src/loose.ts': (s) => s.replace('= 1', '= 2') },
    include: TC, exclude: ['test/shapes.test.ts', 'test/units.test.ts'], rules: ['typecheck-program'] },
  { name: 'tsconfig change with type-check projects: no run_all, every type-check test file', edit: { 'tsconfig.json': (s) => s.replace('"strict": true', '"strict": false') },
    run_all: false, include: TC, exclude: ['test/shapes.test.ts', 'test/units.test.ts'], rules: ['typecheck-program'] },
  { name: 'type-only edit of a type-check test file is not a no-op', edit: { 'test/units.test-d.ts': (s) => s.replace("'cm' | 'm'", "'m' | 'cm'") },
    selected: ['test/units.test-d.ts'], classes: { 'test/units.test-d.ts': 'test' } },
  { name: 'new declaration file in an included directory: every type-check test file', edit: { 'types/extra.d.ts': () => 'declare const EXTRA: number\n' },
    include: TC, rules: ['typecheck-program'] },
  { name: 'new type-check test file', edit: { 'test/extra.test-d.ts': () => "import { expectTypeOf, test } from 'vitest'\ntest('x', () => { expectTypeOf(1).toBeNumber() })\n" },
    include: ['test/extra.test-d.ts'], classes: { 'test/extra.test-d.ts': 'test' } },
  { name: 'type-checked program unknown: every type-check test file for a type-relevant change', edit: { 'src/shapes.ts': (s) => s.replace("r: number }", "r: number; label?: string }") },
    mutate: (B) => { B.typecheck_info.tc = { ok: false, reason: 'self-test' } }, selected: [...TC, 'test/env-fail.test.ts'], rules: ['typecheck-unknown'] },
  { name: 'recording of an older engine (no type-check information): every type-check test file', edit: { 'src/shapes.ts': (s) => s.replace("r: number }", "r: number; label?: string }") },
    mutate: (B) => {
      const tc = B.typecheck_tests
      delete B.typecheck_tests; delete B.typecheck_info; delete B.runtime_tests
      B.no_coverage = [...new Set([...B.no_coverage, ...tc])]
    }, selected: [...TC, 'test/env-fail.test.ts'], rules: ['typecheck-unknown'] },
  { name: 'a failure during the baseline run selects the failed file for every effective change', edit: { 'src/shapes.ts': (s) => s.replace('Math.PI * s.r * s.r', 'Math.PI * s.r ** 2') },
    include: ['test/env-fail.test.ts', 'test/shapes.test.ts', 'test/shapes.test-d.ts'], exclude: ['test/units.test.ts', 'test/slow.test.ts'], rules: ['baseline-failed'] },
  { name: 'source of untracked build output used by a type-check program: the type-check test files using it', edit: { 'lib/src/greet.ts': (s) => s.replace('loud: boolean', 'loud: number') },
    selected: ['test/greet.test-d.ts', 'test/env-fail.test.ts'], rules: ['typecheck-derived'] },
  { name: 'new file outside the included directories (it can take over an existing import): every type-check test file', edit: { 'lib/extra.ts': () => 'export const EXTRA = 1\n' },
    include: TC, rules: ['typecheck-program'] },
  { name: 'type-check information of an older engine version: every type-check test file', edit: { 'src/shapes.ts': (s) => s.replace("r: number }", "r: number; label?: string }") },
    mutate: (B) => { B.typecheck_info.tc.version = 1 }, selected: [...TC, 'test/env-fail.test.ts'], rules: ['typecheck-unknown'] },
  { name: 'README change: nothing', edit: { 'README.md': () => '# toy4\n' }, selected: [] },
]

function checkToy4(b) {
  const errs = []
  const idx = (f) => b.tests.findIndex((t) => t[1] === f)
  if (!(b.main.spawned || []).some((s) => /tsc .*--pretty false/.test(s))) errs.push('typecheck checker spawn not recorded')
  if (!b.typecheck_info || !b.typecheck_info.tc || !b.typecheck_info.tc.ok) errs.push(`typecheck info: ${JSON.stringify(b.typecheck_info)}`)
  else if (!eq(b.typecheck_info.tc.closures['src/shapes.ts'] || [], [idx('test/shapes.test-d.ts')])) errs.push('closure of src/shapes.ts')
  else if (!eq(b.typecheck_info.tc.derived || [], ['lib/dist/greet.d.ts']) || !eq(b.typecheck_info.tc.derived_tests || [], [idx('test/greet.test-d.ts')])) errs.push(`derived=${JSON.stringify(b.typecheck_info.tc.derived)}`)
  if (!eq(b.typecheck_tests || [], TC.map(idx))) errs.push(`typecheck_tests=${JSON.stringify(b.typecheck_tests)}`)
  if ((b.no_coverage || []).length) errs.push(`no_coverage=${JSON.stringify(b.no_coverage)}`)
  if (!eq(b.failed_runtime_tests || [], [idx('test/env-fail.test.ts')])) errs.push(`failed_runtime_tests=${JSON.stringify(b.failed_runtime_tests)} (slow.test.ts must pass with the timeout factor)`)
  if (b.timeout_factor !== 3) errs.push(`timeout_factor=${b.timeout_factor}`)
  return errs.length ? errs.join('; ') : true
}

const SUITES = {
  toy: { dir: 'toy', cases: TOY },
  'toy-noisolate': { dir: 'toy', cases: TOY_NOISO, config: { vitest_args: ['--no-isolate'] }, checkProjects: (b) => b.projects.every((p) => p.isolate === false) || 'isolate not false' },
  toy2: { dir: 'toy2', cases: TOY2, checkProjects: checkToy2 },
  toy3: { dir: 'toy3', cases: TOY3 },
  toy4: { dir: 'toy4', cases: TOY4, checkProjects: checkToy4, typescript: true, expectFailed: ['tc::test/env-fail.test.ts'],
    expectWarnings: [/1 test file\(s\) failed during the baseline run/] },
}

function checkToy2(b) {
  const p = Object.fromEntries(b.projects.map((x) => [x.name, x]))
  const errs = []
  if (!p.shared || p.shared.isolate !== false) errs.push('project shared: isolate not false')
  if (!p.iso || p.iso.isolate !== true || p.iso.shared_workers) errs.push('project iso: not isolated')
  if (!p.vm || p.vm.pool !== 'vmThreads') errs.push('project vm: pool not recorded')
  if (!(b.config_files || []).includes('setup/global-helper.ts')) errs.push('globalSetup import not in config files')
  if (!Object.keys(b.flows || {}).length) errs.push('no flows recorded')
  if (!Object.keys(b.durations || {}).length) errs.push('no durations recorded')
  return errs.length ? errs.join('; ') : true
}

function sh(cwd, cmd, args, opts = {}) { return execFileSync(cmd, args, { cwd, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], ...opts }) }

function setup(version, toy, withTypescript = false) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `tia-vitest-${toy}-${version}-`))
  fs.cpSync(path.join(HERE, toy), dir, { recursive: true })
  const deps = path.join(HERE, `deps-${version}`, 'node_modules')
  if (!withTypescript) fs.symlinkSync(deps, path.join(dir, 'node_modules'))
  else {
    // a node_modules of links: the installed test dependencies plus the engine's TypeScript (the
    // type checker Vitest starts for type-check projects); nothing is installed or changed
    const nm = path.join(dir, 'node_modules')
    fs.mkdirSync(path.join(nm, '.bin'), { recursive: true })
    for (const e of fs.readdirSync(deps)) if (e !== '.bin') fs.symlinkSync(path.join(deps, e), path.join(nm, e))
    for (const e of fs.readdirSync(path.join(deps, '.bin'))) fs.symlinkSync(path.join(deps, '.bin', e), path.join(nm, '.bin', e))
    const tsDir = path.join(HERE, '..', 'node_modules', 'typescript')
    fs.symlinkSync(fs.realpathSync(tsDir), path.join(nm, 'typescript'))
    fs.symlinkSync(path.join(fs.realpathSync(tsDir), 'bin', 'tsc'), path.join(nm, '.bin', 'tsc'))
  }
  if (!fs.existsSync(path.join(dir, '.gitignore'))) fs.writeFileSync(path.join(dir, '.gitignore'), 'node_modules\n')
  sh(dir, 'git', ['init', '-q', '-b', 'master'])
  sh(dir, 'git', ['add', '-A'])
  sh(dir, 'git', ['-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'base'])
  return dir
}

function eq(a, b) { return JSON.stringify([...a].sort()) === JSON.stringify([...b].sort()) }

function checkContract(r) {
  const errs = []
  for (const k of ['schema_version', 'engine', 'status', 'base', 'granularity', 'run_all', 'run_all_reasons', 'selected', 'groups', 'time', 'changed', 'precise', 'safety', 'safety_reasons']) {
    if (!(k in r)) errs.push(`missing field ${k}`)
  }
  if (r.schema_version !== 2) errs.push('schema_version != 2')
  if (r.engine !== 'vitest' || r.granularity !== 'files') errs.push('engine/granularity')
  if (r.status === 'ok' && !(r.time && typeof r.time.share === 'number')) errs.push('time.share missing')
  if (r.run_all && !r.run_all_reasons.length) errs.push('run_all without run_all_reasons')
  if (!r.run_all) {
    const inGroups = new Set(r.groups.flatMap((g) => g.tests))
    for (const t of r.selected) if (!inGroups.has(t)) errs.push(`selected ${t} in no group`)
  }
  return errs
}

async function runSuite(version, name) {
  const S = SUITES[name]
  const dir = setup(version, S.dir, S.typescript)
  const bdir = path.join(dir, '..', path.basename(dir) + '-baseline')
  let cfgFile = null
  if (S.config) {
    cfgFile = path.join(dir, '..', path.basename(dir) + '-config.json')
    fs.writeFileSync(cfgFile, JSON.stringify(S.config))
  }
  let fails = 0
  try {
    const meta = await baseline({ arena: dir, out: bdir, config: cfgFile })
    console.log(`[${version}/${name}] baseline: ${meta.n_tests} test files, ${meta.seconds.toFixed(1)} s, failed: ${meta.failed_test_files.length}, warnings: ${meta.warnings.length}`)
    for (const w of meta.warnings) console.log(`   warning: ${w}`)
    if (!eq(meta.failed_test_files, S.expectFailed || [])) { console.log(`[${version}/${name}] FAIL baseline failing test files: ${meta.failed_test_files.join(', ')}`); fails++ }
    for (const re of S.expectWarnings || []) {
      const ok = (meta.console_warnings || []).some((w) => re.test(w))
      console.log(`[${version}/${name}] ${ok ? 'ok  ' : 'FAIL'} console warning ${re}`)
      if (!ok) fails++
    }
    const B = JSON.parse(fs.readFileSync(path.join(bdir, 'baseline.json'), 'utf8'))
    if (S.checkProjects) {
      const ok = S.checkProjects(B)
      console.log(`[${version}/${name}] ${ok === true ? 'ok  ' : 'FAIL'} recorded configuration${ok === true ? '' : ': ' + ok}`)
      if (ok !== true) fails++
    }
    for (const c of S.cases) {
      sh(dir, 'git', ['reset', '-q', '--hard'])
      sh(dir, 'git', ['clean', '-fdq'])
      for (const [f, fn] of Object.entries(c.edit || {})) {
        const p = path.join(dir, f)
        const old = fs.existsSync(p) ? fs.readFileSync(p, 'utf8') : ''
        fs.mkdirSync(path.dirname(p), { recursive: true })
        fs.writeFileSync(p, fn(old))
      }
      for (const f of c.del || []) fs.rmSync(path.join(dir, f))
      let sdir = bdir
      if (c.mutate) {
        sdir = bdir + '-mut'
        fs.rmSync(sdir, { recursive: true, force: true })
        fs.cpSync(bdir, sdir, { recursive: true })
        const bj = JSON.parse(fs.readFileSync(path.join(sdir, 'baseline.json'), 'utf8'))
        c.mutate(bj)
        fs.writeFileSync(path.join(sdir, 'baseline.json'), JSON.stringify(bj))
      }
      const r = await select({ arena: dir, baseline: sdir })
      const r2 = await select({ arena: dir, baseline: sdir })
      if (c.mutate) fs.rmSync(sdir, { recursive: true, force: true })
      const errs = checkContract(r)
      delete r.seconds
      delete r2.seconds
      if (JSON.stringify(r) !== JSON.stringify(r2)) errs.push('not deterministic')
      if (r.status !== 'ok') errs.push(`status ${r.status}: ${r.error}`)
      if (c.run_all !== undefined && r.run_all !== c.run_all) errs.push(`run_all=${r.run_all}`)
      for (const rule of c.runAllRules || []) if (!r.run_all_reasons.some((x) => x.rule === rule)) errs.push(`missing run_all rule ${rule}`)
      if (c.selected && (r.run_all || !eq(r.selected, c.selected))) errs.push(`selected=${JSON.stringify(r.selected)}`)
      if (c.precise && !eq(r.precise, c.precise)) errs.push(`precise=${JSON.stringify(r.precise)}`)
      if (c.safety && !eq(r.safety, c.safety)) errs.push(`safety=${JSON.stringify(r.safety)}`)
      for (const t of c.include || []) if (!r.selected.includes(t)) errs.push(`${t} not selected`)
      for (const t of c.exclude || []) if (r.run_all || r.selected.includes(t)) errs.push(`${t} selected`)
      for (const rule of c.rules || []) if (!r.safety_reasons.some((x) => x.rule === rule)) errs.push(`missing rule ${rule}`)
      for (const rule of c.norules || []) if (r.safety_reasons.some((x) => x.rule === rule)) errs.push(`unexpected rule ${rule}`)
      for (const [reason, rule, p] of c.groups || []) if (!r.groups.some((g) => g.reason === reason && g.rule === rule && g.path === p)) errs.push(`missing group ${reason}/${rule}/${p}`)
      for (const [f, cls] of Object.entries(c.classes || {})) {
        const got = r.changed.find((x) => x.path === f)
        if (!got || got.class !== cls) errs.push(`${f} class=${got && got.class}`)
      }
      console.log(`[${version}/${name}] ${errs.length ? 'FAIL' : 'ok  '} ${c.name}${errs.length ? ': ' + errs.join('; ') : ''}`)
      if (errs.length) { fails++; console.log('       ' + JSON.stringify({ ...r, groups: undefined, load_level: undefined })) }
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    fs.rmSync(bdir, { recursive: true, force: true })
    if (cfgFile) fs.rmSync(cfgFile, { force: true })
  }
  return fails
}

// commit-keyed store, --base, no-baseline, CLI exit codes
async function runStore(version) {
  const dir = setup(version, 'toy')
  const store = path.join(dir, '..', path.basename(dir) + '-store')
  let fails = 0
  const check = (label, errs) => {
    console.log(`[${version}/store] ${errs.length ? 'FAIL' : 'ok  '} ${label}${errs.length ? ': ' + errs.join('; ') : ''}`)
    if (errs.length) fails++
  }
  const cli = (args) => {
    try { return { code: 0, out: execFileSync(process.execPath, [BIN, ...args], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }) } } catch (e) { return { code: e.status, out: e.stdout } }
  }
  try {
    const base = sh(dir, 'git', ['rev-parse', 'HEAD']).trim()
    const b = cli(['baseline', '--arena', dir, '--store', store])
    check('baseline --store writes <store>/<commit>/', b.code === 0 && fs.existsSync(path.join(store, base, 'baseline.json')) ? [] : [`exit ${b.code}`])
    // a feature branch: one commit on top of the base plus an uncommitted change
    sh(dir, 'git', ['checkout', '-qb', 'feature'])
    fs.writeFileSync(path.join(dir, 'src/math.ts'), fs.readFileSync(path.join(dir, 'src/math.ts'), 'utf8').replace('return a * b', 'return a * b * 1'))
    sh(dir, 'git', ['-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qam', 'feature'])
    fs.writeFileSync(path.join(dir, 'src/math.ts'), fs.readFileSync(path.join(dir, 'src/math.ts'), 'utf8').replace('count = 10', 'count = 11'))
    let r = JSON.parse(cli(['select', '--arena', dir, '--store', store, '--base', 'master', '--json']).out)
    const e1 = checkContract(r)
    if (r.base.commit !== base || r.base.ref !== 'master') e1.push(`base=${JSON.stringify(r.base)}`)
    if (r.run_all || !eq(r.selected, ['test/counter.test.ts', 'test/mul.test.ts'])) e1.push(`selected=${JSON.stringify(r.selected)} run_all=${r.run_all}`)
    if (!(r.time.share > 0 && r.time.share < 1)) e1.push(`time=${JSON.stringify(r.time)}`)
    check('select --base REF: committed + uncommitted changes since the merge base', e1)
    r = JSON.parse(cli(['select', '--arena', dir, '--store', store, '--json']).out)
    const e2 = checkContract(r)
    if (!r.run_all || !r.run_all_reasons.some((x) => x.rule === 'no-baseline') || r.selected.length < 6) e2.push(`run_all=${r.run_all} reasons=${JSON.stringify(r.run_all_reasons)} n=${r.selected.length}`)
    check('select without a recording for HEAD: run_all (no-baseline), universe from the store', e2)
    const bad = cli(['select', '--arena', dir, '--store', store, '--base', 'no-such-ref', '--json'])
    let rb = {}
    try { rb = JSON.parse(bad.out) } catch {}
    // a large JSON answer through a pipe (more than 64 KiB) must arrive complete
    sh(dir, 'git', ['checkout', '-qf', 'master'])
    fs.mkdirSync(path.join(dir, 'test/many'), { recursive: true })
    for (let i = 0; i < 2500; i++) fs.writeFileSync(path.join(dir, `test/many/generated-test-file-number-${String(i).padStart(5, '0')}.test.ts`), "import { test } from 'vitest'\ntest('x', () => {})\n")
    const big = cli(['select', '--arena', dir, '--store', store, '--json'])
    let rbig = null
    try { rbig = JSON.parse(big.out) } catch {}
    check(`large output through a pipe (${(big.out || '').length} bytes)`, rbig && rbig.selected.length >= 2500 && (big.out || '').length > 65536 ? [] : [`exit ${big.code}, ${(big.out || '').length} bytes, parsed=${!!rbig}`])
    fs.rmSync(path.join(dir, 'test/many'), { recursive: true, force: true })
    // a recording of a browser-mode project degrades to run_all with a reason
    const bjPath = path.join(store, base, 'baseline.json')
    const bj = JSON.parse(fs.readFileSync(bjPath, 'utf8'))
    bj.projects[0].browser = true
    const bjAlt = store + '-browser'
    fs.cpSync(path.join(store, base), bjAlt, { recursive: true })
    fs.writeFileSync(path.join(bjAlt, 'baseline.json'), JSON.stringify(bj))
    fs.writeFileSync(path.join(dir, 'src/math.ts'), fs.readFileSync(path.join(dir, 'src/math.ts'), 'utf8').replace('return a * b', 'return a * b * 1'))
    const rbr = JSON.parse(cli(['select', '--arena', dir, '--baseline', bjAlt, '--json']).out)
    sh(dir, 'git', ['checkout', '-qf', 'master'])
    check('browser-mode project: run_all (browser-mode)', rbr.status === 'ok' && rbr.run_all && rbr.run_all_reasons.some((x) => x.rule === 'browser-mode') ? [] : [JSON.stringify(rbr.run_all_reasons)])
    check('select with an unknown --base: status error, exit 1', bad.code === 1 && rb.status === 'error' && rb.run_all === true ? [] : [`exit ${bad.code} ${bad.out}`])
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    fs.rmSync(store, { recursive: true, force: true })
    fs.rmSync(store + '-browser', { recursive: true, force: true })
  }
  return fails
}

const argv = process.argv.slice(2)
const si = argv.indexOf('--suite')
const only = si >= 0 ? argv[si + 1].split(',') : null
const versions = argv.filter((a, i) => /^v\d$/.test(a) && argv[i - 1] !== '--suite')
let total = 0
// transform-hash normalisation (tsconfig re-transform check): comments appended by Vite/Vitest and
// the run-dependent order of Vite's SSR import bindings must not count as a difference
{
  const a = 'const __vite_ssr_import_0__ = await x;\nconst b = __vite_ssr_import_1__.default["b"];const a = __vite_ssr_import_0__.default["a"];\nf(a, b)\n//# sourceMappingURL=data:1\n//# vitestCache=abc\n'
  const b = 'const __vite_ssr_import_0__ = await x;\nconst a = __vite_ssr_import_0__.default["a"];const b = __vite_ssr_import_1__.default["b"];\nf(a, b)\n//# sourceMappingURL=data:2'
  const c = 'const __vite_ssr_import_0__ = await x;\nconst a = __vite_ssr_import_0__.default["a"];const b = __vite_ssr_import_1__.default["b"];\nf(b, a)'
  const ok = normalizeCode(a) === normalizeCode(b) && normalizeCode(b) !== normalizeCode(c)
  console.log(`[common] ${ok ? 'ok  ' : 'FAIL'} transform normalisation`)
  if (!ok) total++
}
{
  const o = Buffer.from('{\n  // c\n  "compilerOptions": {"target": "esnext", "paths": {"a": ["./b"]}, "strict": true,},\n  "include": ["src"]}')
  const ok = !tsResolutionMayChange(o, Buffer.from('{"compilerOptions": {"target": "es2019", "paths": {"a": ["./b"]}}, "include": ["src"]}')) &&
    tsResolutionMayChange(o, Buffer.from('{"compilerOptions": {"target": "esnext", "paths": {"a": ["./c"]}, "strict": true}, "include": ["src"]}')) &&
    tsResolutionMayChange(o, Buffer.from('{"compilerOptions": {"target": "esnext", "paths": {"a": ["./b"]}, "strict": true}, "include": ["src", "x"]}')) &&
    tsResolutionMayChange(o, Buffer.from('{bad'))
  console.log(`[common] ${ok ? 'ok  ' : 'FAIL'} tsconfig option classes (resolution vs emit/type-only)`)
  if (!ok) total++
}
for (const v of versions.length ? versions : ['v4', 'v5']) {
  for (const name of Object.keys(SUITES)) if (!only || only.includes(name)) total += await runSuite(v, name)
  if (!only || only.includes('store')) total += await runStore(v)
}
console.log(total ? `${total} failure(s)` : 'all self-tests passed')
process.exit(total ? 1 : 0)
