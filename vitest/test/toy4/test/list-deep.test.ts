import fs from 'node:fs'
import { expect, test } from 'vitest'
// lists data/ recursively (sees everything below)
test('lists data/ recursively', () => {
  expect(fs.readdirSync(new URL('../data', import.meta.url), { recursive: true }).map(String)).toContain('sub')
})
