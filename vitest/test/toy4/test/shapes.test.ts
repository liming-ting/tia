import { expect, test } from 'vitest'
import { area } from '../src/shapes'
test('area', () => { expect(Math.round(area({ kind: 'circle', r: 1 }))).toBe(3) })
