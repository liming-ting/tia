import { expect, test } from 'vitest'
// takes longer than the configured testTimeout (300 ms): passes at baseline only because the
// engine multiplies timeouts (baseline_timeout_factor)
test('slow', async () => {
  await new Promise((r) => setTimeout(r, 450))
  expect(1).toBe(1)
})
