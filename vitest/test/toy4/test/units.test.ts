import { expect, test } from 'vitest'
import { toCm } from '../src/units'
test('toCm', () => { expect(toCm(2, 'm')).toBe(200) })
