import { expectTypeOf, test } from 'vitest'
import type { Unit } from '../src/units'
test('units', () => {
  expectTypeOf<Unit>().toEqualTypeOf<'cm' | 'm'>()
})
