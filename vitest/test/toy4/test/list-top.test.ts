import fs from 'node:fs'
import { expect, test } from 'vitest'
// lists data/ (its entry data/sub is tracked: unaffected by what writer.test.ts writes below it)
test('lists data/', () => { expect(fs.readdirSync(new URL('../data', import.meta.url))).toContain('sub') })
