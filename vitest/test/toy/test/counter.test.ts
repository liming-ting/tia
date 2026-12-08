import { expect, test } from 'vitest'
import { Counter } from '../src/math'

test('counter', () => {
  expect(new Counter().inc()).toBe(11)
})
