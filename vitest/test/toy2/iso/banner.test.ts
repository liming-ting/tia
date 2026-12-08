import { test, expect } from 'vitest'
import { banner } from './src/banner'
test('banner', () => { expect(banner).toBe('toy banner') })
