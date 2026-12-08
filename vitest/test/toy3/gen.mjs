import fs from 'node:fs'
const v = fs.readFileSync(new URL('./gen-src/value.txt', import.meta.url), 'utf8').trim()
fs.mkdirSync(new URL('./gen/', import.meta.url), { recursive: true })
fs.writeFileSync(new URL('./gen/out.js', import.meta.url), `export const value = ${JSON.stringify(v)}\n`)
