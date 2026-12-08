import fs from 'node:fs'
import path from 'node:path'

export function loadData(): string {
  return fs.readFileSync(path.join(process.cwd(), 'fixtures', 'data.txt'), 'utf8').trim()
}
