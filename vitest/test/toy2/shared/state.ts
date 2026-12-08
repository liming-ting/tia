export const registry: string[] = []
registry.push('boot')
export function add(x: string) { registry.push(x); return registry.length }
