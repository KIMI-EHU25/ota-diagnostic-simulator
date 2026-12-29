import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './e2e-live',
  timeout: 70_000,
  expect: { timeout: 12_000 },
  workers: 1,
  fullyParallel: false,
  reporter: [['list']],
  use: { headless: true, trace: 'off', screenshot: 'off' },
});
