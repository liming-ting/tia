import { expectTypeOf, test } from 'vitest'
import { area, type Shape } from '../src/shapes'
test('area takes a shape', () => {
  expectTypeOf(area).parameter(0).toEqualTypeOf<Shape>()
  expectTypeOf(area).returns.toBeNumber()
})
