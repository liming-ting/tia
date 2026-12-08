import { test, expect } from 'vitest'
import { names } from './src/registry'
test('registry', () => { expect(names).toEqual(['a']) })
