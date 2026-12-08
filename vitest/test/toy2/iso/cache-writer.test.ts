import { test, expect } from 'vitest'
import { fill } from './src/cache'
test('fills the cache', () => { expect(fill()).toBe(55) })
