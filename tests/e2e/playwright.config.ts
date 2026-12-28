import { defineConfig } from '@playwright/test'

// Buzz <-> Hermes E2E: no browser needed — the "UI" is the NIP-29 relay and the
// `nak` CLI. Playwright gives us a runner + retries for the async wait-for-reply.
export default defineConfig({
  testDir: '.',
  timeout: 120_000,
  expect: { timeout: 90_000 },
  retries: 1,
  reporter: [['list']],
})
