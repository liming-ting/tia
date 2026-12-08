import { test, expect } from 'vitest'
const h = (type: string, props: any) => ({ type, props })
const createEl = (type: string, props: any) => ({ type: type + '!', props })
test('jsx', () => { const el: any = <b>x</b>; expect(el.type[0]).toBe('b') })
