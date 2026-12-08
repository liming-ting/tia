import { createRequire } from 'node:module'
const require = createRequire(import.meta.url)
export function level(): number { return require('./conf.cjs').level }
