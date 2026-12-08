import { test, expect } from 'vitest'
import { plain } from './src/plain'
test('plain', () => { expect(plain()).toBe('plain') })
