import { test, expect, inject } from 'vitest'
import { Box } from './src/klass'
test('box', () => { expect(new Box().get()).toBe(1); expect(inject('greeting' as never)).toBe('hello'); expect((globalThis as any).__setup).toBe(7) })
