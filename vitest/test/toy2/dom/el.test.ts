import { test, expect } from 'vitest'
import { make } from './el'
test('dom', () => { expect(make('p').outerHTML).toBe('<p>x</p>') })
