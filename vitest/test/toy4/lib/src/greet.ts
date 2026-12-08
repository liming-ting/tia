// source of the build output lib/dist/greet.d.ts (not tracked: produced by a build step)
export interface Greeting { text: string; loud: boolean }
export function greet(name: string): Greeting { return { text: `hi ${name}`, loud: false } }
