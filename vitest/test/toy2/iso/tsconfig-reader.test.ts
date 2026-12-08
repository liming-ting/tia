import { test, expect } from 'vitest'
import fs from 'node:fs'
test('reads tsconfig.json', () => { expect(JSON.parse(fs.readFileSync(new URL('../tsconfig.json', import.meta.url), 'utf8')).compilerOptions.strict).toBe(true) })
