import { test, expect } from 'vitest'
import { load } from './src/i18n'
test('english', async () => { expect(await load('en')).toBe('hello') })
