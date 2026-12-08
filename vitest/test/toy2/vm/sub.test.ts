import { test, expect } from 'vitest'
import { vmSub } from './v'
test('vm sub', () => { expect(vmSub(3, 2)).toBe(1) })
