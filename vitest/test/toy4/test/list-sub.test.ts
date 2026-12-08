import fs from 'node:fs'
import { expect, test } from 'vitest'
// lists data/sub/ (sees data/sub/gen when writer.test.ts ran first)
test('lists data/sub/', () => { expect(fs.readdirSync(new URL('../data/sub', import.meta.url))).toContain('keep.txt') })
