import { defineConfig } from '@playwright/test'

// Стенд GitHub Actions (stand.yml): один воркер, тесты делят один compose-стек и один набор
// кампаний. Сеть браузера закрыта: всё, что не loopback, перехватывается в tests/stand.ts.
export default defineConfig({
  testDir: './tests',
  timeout: 90_000,
  expect: { timeout: 15_000 },
  workers: 1,
  fullyParallel: false,
  retries: 0,
  reporter: [
    ['list'],
    ['json', { outputFile: process.env.E2E_JSON_OUT || '/tmp/stand-reports/e2e.json' }],
  ],
  globalSetup: './tests/global-setup.ts',
  use: {
    headless: true,
    channel: 'chrome',
    screenshot: 'only-on-failure',
    trace: 'off',
  },
  outputDir: process.env.E2E_ARTIFACTS || '/tmp/stand-reports/e2e-artifacts',
})
