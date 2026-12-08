import { execFileSync } from 'node:child_process'
// generates gen/out.js (git-ignored) from gen-src/value.txt in a child process
export default function setup() {
  execFileSync(process.execPath, [new URL('./gen.mjs', import.meta.url).pathname])
}
