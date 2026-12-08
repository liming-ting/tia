import { expect, test } from 'vitest'
import { mul, RATES } from '../src/math'

test('mul', () => {
  expect(mul(2, 3)).toBe(6)
  expect(RATES.high).toBe(3)
})
