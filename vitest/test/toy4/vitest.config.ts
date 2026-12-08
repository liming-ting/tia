import { defineConfig } from 'vitest/config'
export default defineConfig({
  test: {
    projects: [
      { extends: true, test: { name: 'tc', include: ['test/**/*.test.ts'], testTimeout: 300,
        typecheck: { enabled: true, include: ['test/**/*.test-d.ts'], tsconfig: './tsconfig.json' } } },
    ],
  },
})
