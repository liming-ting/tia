import { test, expect } from 'vitest'
import { vmAdd } from './v'
test('vm add', () => { expect(vmAdd(1, 2)).toBe(3) })
