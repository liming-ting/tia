import { test, expect } from 'vitest'
import { level } from './src/confuser'
test('level from a natively required JSON file', () => { expect(level()).toBe(3) })
