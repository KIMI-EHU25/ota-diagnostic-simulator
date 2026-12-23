import { defineConfig } from '@playwright/test';
import baseConfig from './playwright.config';

// `npm run screenshots` uses this config: it runs only e2e/screenshots.spec.ts
// and shares the built-file server and Chromium setup of playwright.config.ts.
// Keeping it out of the default config means `npm run test:e2e` (and CI) never
// writes screenshots into docs/images.
const chromium = baseConfig.projects?.find((project) => project.name === 'chromium');

if (!chromium) {
  throw new Error('playwright.config.ts must define the chromium project');
}

export default defineConfig({
  ...baseConfig,
  testMatch: /screenshots\.spec\.ts$/,
  projects: [{ name: 'screenshots', use: chromium.use }],
});
