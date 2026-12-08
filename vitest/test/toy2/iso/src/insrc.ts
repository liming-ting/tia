export function triple(n: number) { return n * 3 }
if (import.meta.vitest) {
  const { test, expect } = import.meta.vitest
  test('triple', () => { expect(triple(2)).toBe(6) })
}
