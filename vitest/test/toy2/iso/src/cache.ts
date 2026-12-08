import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import crypto from 'node:crypto'
import { expensive } from './compute'
// a cache on disk shared by every test file of a run (keyed by the project directory)
export const CACHE = path.join(os.tmpdir(), 'tia-toy2-' + crypto.createHash('sha1').update(process.cwd()).digest('hex').slice(0, 12), 'value.json')
export function fill(): number {
  const v = expensive(10)
  fs.mkdirSync(path.dirname(CACHE), { recursive: true })
  fs.writeFileSync(CACHE, JSON.stringify(v))
  return v
}
export function readCached(): number {
  return JSON.parse(fs.readFileSync(CACHE, 'utf8'))
}
