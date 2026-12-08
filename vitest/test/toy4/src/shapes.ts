export interface Shape { kind: 'circle'; r: number }
export function area(s: Shape): number {
  return Math.PI * s.r * s.r
}
