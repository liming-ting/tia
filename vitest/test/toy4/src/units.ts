export type Unit = 'cm' | 'm'
export function toCm(x: number, u: Unit): number {
  return u === 'm' ? x * 100 : x
}
