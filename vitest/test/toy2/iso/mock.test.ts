import { test, expect, vi } from 'vitest'
import { doubled } from './src/useApi'
vi.mock('./src/api')
test('automocked api', () => { expect(doubled()).toBeNaN() })
