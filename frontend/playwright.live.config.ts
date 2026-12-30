import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './e2e-live',
  // Up to two waits for virtual time (60 s each) and the steps between them.
  timeout: 180_000,
  expect: { timeout: 12_000 },
  workers: 1,
  fullyParallel: false,
  reporter: [['list']],
  use: { headless: true, trace: 'off', screenshot: 'off' },
});
