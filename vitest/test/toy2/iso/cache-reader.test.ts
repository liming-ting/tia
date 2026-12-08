import { test, expect } from 'vitest'
import fs from 'node:fs'
import { CACHE, readCached } from './src/cache'
test('reads the cache written by another test file', async () => {
  for (let i = 0; i < 200 && !fs.existsSync(CACHE); i++) await new Promise((r) => setTimeout(r, 25))
  expect(readCached()).toBe(55)
})
