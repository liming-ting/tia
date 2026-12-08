import { test, expect } from 'vitest'
import { execFileSync } from 'node:child_process'
test('runs a cli in a child process', () => {
  expect(execFileSync(process.execPath, [new URL('./src/cli.mjs', import.meta.url).pathname], { encoding: 'utf8' }).trim()).toBe('42')
})
