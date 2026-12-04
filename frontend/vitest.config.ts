import { readFileSync } from 'node:fs'
import path from 'node:path'
import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

const licensePath = path.resolve(import.meta.dirname, '../LICENSE')

export default defineConfig({
  define: { __NARRAVANT_VERSION__: JSON.stringify(readFileSync(new URL('../VERSION', import.meta.url), 'utf8').trim()) },
  // The test module runner checks both forms of a raw import.
  server: { fs: { allow: [import.meta.dirname, licensePath, `${licensePath}?raw`] } },
  plugins: [react()],
  resolve: {
    alias: {
      '@': path.resolve(import.meta.dirname, './src'),
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    include: ['./src/**/*.test.{ts,tsx}'],
  },
})
