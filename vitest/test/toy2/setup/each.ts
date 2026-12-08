import { beforeAll } from 'vitest'
import { setupValue } from './each-helper'
beforeAll(() => { (globalThis as any).__setup = setupValue() })
