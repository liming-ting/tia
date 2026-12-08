import { test, expect } from 'vitest'
import { up } from '../src/util'
test('up', () => { expect(up('a')).toBe('A') })
