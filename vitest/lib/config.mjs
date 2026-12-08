// Configuration (per project, small JSON file; every key optional).
import fs from 'node:fs'
import path from 'node:path'

export const DEFAULTS = {
  // command used for the baseline run (relative to the arena or absolute)
  vitest_bin: 'node_modules/.bin/vitest',
  // directory (relative to the repository root) the project's test command runs in, for
  // repositories whose Vitest config lives in a sub-package
  cwd: '.',
  // extra arguments of the project's normal full-suite run: project filters, positional file
  // filters, flags. Do NOT put coverage or reporter flags here.
  vitest_args: [],
  // extra environment for the baseline run
  env: {},
  // kill the baseline run after this many seconds (6 hours: an instrumented run takes about 2 to
  // 2.5 times the plain suite)
  baseline_timeout_s: 21600,
  // multiply every project's testTimeout and hookTimeout during the baseline run (instrumented
  // code is slower; a longer timeout only lets a test record more evidence). 1 = unchanged.
  baseline_timeout_factor: 3,
  // documentation-like files: a change selects nothing unless a test read/loaded the file
  ignore: [],
  // configuration-like files: a change selects everything (added to the built-in list)
  run_all: [],
}

export const KNOWN_KEYS = new Set([...Object.keys(DEFAULTS), 'comment', '$comment', 'description'])

export function loadConfig(file) {
  let user = {}
  if (file) {
    user = JSON.parse(fs.readFileSync(file, 'utf8'))
    for (const k of Object.keys(user)) {
      if (!KNOWN_KEYS.has(k)) throw new Error(`unknown config key "${k}" in ${file}`)
    }
  }
  const cfg = { ...DEFAULTS, ...user }
  for (const k of ['vitest_args', 'ignore', 'run_all']) {
    if (!Array.isArray(cfg[k])) throw new Error(`config key ${k} must be an array`)
  }
  for (const k of ['baseline_timeout_s', 'baseline_timeout_factor']) {
    if (typeof cfg[k] !== 'number' || !(cfg[k] > 0)) throw new Error(`config key ${k} must be a positive number`)
  }
  return cfg
}

// Built-in documentation-like globs (a change selects nothing unless the file was read or
// loaded by a test at baseline).
export const BUILTIN_IGNORE = [
  '**/*.md', '**/*.mdx', '**/*.markdown', '**/*.rst', '**/*.adoc',
  'docs/**', 'doc/**', '.github/**', '.changeset/**', '.vscode/**', '.idea/**', '.husky/**',
  '**/CHANGELOG*', '**/LICENSE*', '**/LICENCE*', '**/AUTHORS*', '**/CONTRIBUTORS*', '**/CODEOWNERS',
  '**/.gitignore', '**/.gitattributes', '**/.git-blame-ignore-revs', '**/.mailmap',
  '**/.prettierrc*', '**/.prettierignore', '**/prettier.config.*', '**/.editorconfig',
  '**/.eslintrc*', '**/.eslintignore', '**/eslint.config.*', '**/.stylelintrc*',
  '**/.markdownlint*', '**/.lintstagedrc*', '**/.commitlintrc*', '**/commitlint.config.*',
  '**/codecov.yml', '**/.codecov.yml', '**/renovate.json', '**/.renovaterc*', '**/netlify.toml',
  '**/FUNDING.*', '**/SECURITY.*', '**/BACKERS.*',
  // CI services, editors, linters/formatters and release tooling: read by programs that are not
  // part of a local Vitest run (still guarded by test/main-process read evidence and by
  // references from configuration files, see select.mjs)
  '.circleci/**', '.gitlab/**', '**/.gitlab-ci.yml', '**/.travis.yml', '**/appveyor.yml', '**/azure-pipelines.yml',
  '.devcontainer/**', '**/.gitpod.yml', '.cursor/**', '.claude/**', '.zed/**', '.fleet/**',
  '**/biome.json', '**/biome.jsonc', '**/.oxlintrc*', '**/oxlint.json', '**/dprint.json', '**/.dprint.json',
  '**/cspell.json', '**/.cspell.json', '**/cspell.config.*', '**/_typos.toml', '**/.typos.toml', '**/knip.json', '**/knip.config.*',
  '**/.npmignore', '**/.dockerignore', '**/renovate.json5', '**/.size-limit*', '**/typedoc.json', '**/vercel.json',
]

// Built-in configuration-like globs (a change runs everything): package manifests and
// lockfiles, TypeScript/Vite/Vitest/Babel/SWC configuration, .env files (Vite exposes them to
// code), workspace and toolchain version files.
export const BUILTIN_RUN_ALL = [
  '**/package.json', '**/package-lock.json', '**/npm-shrinkwrap.json', '**/pnpm-lock.yaml',
  '**/pnpm-workspace.yaml', '**/yarn.lock', '**/bun.lock', '**/bun.lockb', '**/.npmrc', '**/.yarnrc',
  '**/.yarnrc.yml', '**/.pnpmfile.cjs', '**/.pnp.cjs', '**/.pnp.loader.mjs',
  '**/tsconfig*.json', '**/jsconfig*.json',
  '**/vite.config.*', '**/vitest.config.*', '**/vitest.workspace.*', '**/vitest.projects.*',
  '**/vite.*.config.*', '**/vitest.*.config.*',
  '**/.env', '**/.env.*',
  '**/babel.config.*', '**/.babelrc', '**/.babelrc.*', '**/.swcrc', '**/postcss.config.*',
  '**/.browserslistrc', '**/.nvmrc', '**/.node-version', '**/.tool-versions',
]

// TypeScript/JavaScript project configuration: affects tests only through what Vite and the
// project's plugins emit for the loaded modules (checked by re-transforming them), or through
// test files that read it (fs evidence). Type-checking projects run everything.
export const TS_PROJECT_CONFIG = ['**/tsconfig*.json', '**/jsconfig*.json']

export function resolveArena(p) {
  return path.resolve(p)
}
