import { expect, test } from 'vitest'

test('snap', () => {
  expect({ a: 1 }).toMatchSnapshot()
})
