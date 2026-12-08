import { expect, test } from 'vitest'
import { loadData } from '../src/data'

test('data', () => {
  expect(loadData()).toBe('forty-two')
})
