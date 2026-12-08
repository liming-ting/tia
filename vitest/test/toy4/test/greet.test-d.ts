import { expectTypeOf, test } from 'vitest'
import { greet } from '../lib/dist/greet'
test('greet', () => {
  expectTypeOf(greet('a').loud).toBeBoolean()
})
