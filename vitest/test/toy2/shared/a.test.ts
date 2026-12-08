import { test, expect } from 'vitest'
import { registry } from './state'
test('a', () => { expect(registry[0]).toBe('boot') })
