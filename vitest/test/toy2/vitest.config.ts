import { defineConfig } from 'vitest/config'
import fs from 'node:fs'
// a local plugin that reads a data file in the main process at transform time
const banner = () => ({
  name: 'toy-banner',
  transform(code: string, id: string) {
    if (id.endsWith('/iso/src/banner.ts')) {
      return code.replace('__BANNER__', JSON.stringify(fs.readFileSync(new URL('./data/banner.txt', import.meta.url), 'utf8').trim()))
    }
  },
})
export default defineConfig({
  plugins: [banner()],
  test: {
    projects: [
      { extends: true, test: { name: 'iso', include: ['iso/**/*.test.ts', 'iso/**/*.test.tsx'], includeSource: ['iso/src/**/*.ts'],
        globalSetup: ['./setup/global.ts'], setupFiles: ['./setup/each.ts'] } },
      { extends: true, test: { name: 'shared', include: ['shared/**/*.test.ts'], isolate: false } },
      { extends: true, test: { name: 'vm', include: ['vm/**/*.test.ts'], pool: 'vmThreads' } },
      { extends: true, test: { name: 'dom', include: ['dom/**/*.test.ts'], environment: 'happy-dom' } },
    ],
  },
})
