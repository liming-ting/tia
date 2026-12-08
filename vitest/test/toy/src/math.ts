import type { Rate } from './types'
import { never } from './rare'

export const RATES: Record<string, Rate> = { low: 1, high: 3 }
const OFFSET = 0
;(globalThis as any).__toyLoads = ((globalThis as any).__toyLoads || 0) + 1

export function add(a: number, b: number): number {
  return a + b + OFFSET
}

export function mul(a: number, b: number): number {
  if (a === 12345) return never()
  return a * b
}

export class Counter {
  count = 10
  inc(): number {
    return ++this.count
  }
}
