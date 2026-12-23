import { defineConfig, devices } from '@playwright/test';

// Playwright always runs against the built files (`npm run build`), served from a
// subdirectory exactly like a plain static host. There is no SPA fallback: a
// missing file is a 404. `e2e/support/serve-built.mjs` does the serving.
const HOST = '127.0.0.1';
const PORT = 4173;
const BASE_PATH = '/ota-demo/';
const BASE_URL = `http://${HOST}:${PORT}${BASE_PATH}`;

const isCI = Boolean(process.env.CI);

export default defineConfig({
  testDir: './e2e',
  outputDir: './test-results',
  fullyParallel: false,
  forbidOnly: true,
  retries: isCI ? 1 : 0,
  workers: 1,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: [['list']],
  use: {
    baseURL: BASE_URL,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'off',
    colorScheme: 'light',
    locale: 'en-US',
    timezoneId: 'UTC',
  },
  projects: [
    {
      name: 'chromium',
      // Screenshots are a separate task: `npm run screenshots` uses
      // playwright.screenshots.config.ts so a normal e2e run never writes into
      // docs/images.
      testIgnore: /screenshots\.spec\.ts$/,
      use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } },
    },
  ],
  webServer: {
    command: 'node e2e/support/serve-built.mjs',
    url: BASE_URL,
    reuseExistingServer: !isCI,
    timeout: 60_000,
  },
});
