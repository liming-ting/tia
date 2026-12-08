import { expect, test } from 'vitest'
import { area } from '../src/shapes'
// fails only during the baseline run (stands for a test slowed down by the instrumentation)
test('fails during the baseline run', () => {
  expect(area({ kind: 'circle', r: 0 })).toBe(0)
  expect(process.env.TIA_VITEST_OUT ? 'baseline' : 'plain').toBe('plain')
})
