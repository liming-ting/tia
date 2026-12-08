import fs from 'node:fs'
import { expect, test } from 'vitest'
import { toCm } from '../src/units'
// writes data/sub/gen/out.json (data/sub holds tracked files, data/sub/gen does not exist before)
test('writes a file below a tracked directory', () => {
  const dir = new URL('../data/sub/gen/', import.meta.url)
  fs.mkdirSync(dir, { recursive: true })
  fs.writeFileSync(new URL('out.json', dir), JSON.stringify({ v: toCm(1, 'm') }))
  expect(toCm(1, 'cm')).toBe(1)
})
