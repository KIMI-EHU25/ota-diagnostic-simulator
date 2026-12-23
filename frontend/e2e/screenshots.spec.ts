import { mkdir } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { expect, test, type Page } from '@playwright/test';

// `npm run screenshots` writes unedited screenshots of the built page to
// docs/images/: desktop and phone, light and dark. The page opens at the
// t = 600 s checkpoint, paused, so both themes show the same evidence. Scrolled
// and pressed views go to an ignored folder for manual inspection.
//
// Theme: the page is expected to follow the system colour scheme on first load
// (the accepted prototype does). If the real page only switches by its theme
// button, use that button here instead of emulateMedia.
const outDir =
  process.env.SCREENSHOT_DIR ?? fileURLToPath(new URL('../../docs/images/', import.meta.url));
// The scrolled and pressed views are useful for manual inspection but no document
// embeds them, so they go to the ignored test-results folder instead of docs/images/.
const extraDir =
  process.env.SCREENSHOT_EXTRA_DIR ??
  fileURLToPath(new URL('../test-results/screenshots-extra/', import.meta.url));

async function openAtBarrier(page: Page, colorScheme: 'light' | 'dark') {
  await page.emulateMedia({ colorScheme });
  await page.goto('./');
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
  await page.waitForLoadState('networkidle');
}

test.beforeAll(async () => {
  await mkdir(outDir, { recursive: true });
  await mkdir(extraDir, { recursive: true });
});

test.describe('desktop', () => {
  test.use({ viewport: { width: 1440, height: 900 } });

  for (const scheme of ['light', 'dark'] as const) {
    test(`desktop ${scheme}`, async ({ page }) => {
      await openAtBarrier(page, scheme);
      await page.screenshot({
        path: path.join(outDir, `compare-1440-${scheme}.png`),
        animations: 'disabled',
      });
      await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
      await page.screenshot({
        path: path.join(extraDir, `compare-1440-${scheme}-bottom.png`),
        animations: 'disabled',
      });
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.getByRole('button', { name: '400 s', exact: true }).click();
      await page.getByRole('button', { name: '10x', exact: true }).click();
      await page.getByRole('button', { name: '400 s', exact: true }).hover();
      await page.screenshot({
        path: path.join(extraDir, `compare-1440-${scheme}-pressed.png`),
        animations: 'disabled',
      });
    });
  }
});

test.describe('phone', () => {
  test.use({
    viewport: { width: 390, height: 844 },
    deviceScaleFactor: 2,
    isMobile: true,
    hasTouch: true,
  });

  for (const scheme of ['light', 'dark'] as const) {
    test(`phone ${scheme}`, async ({ page }) => {
      await openAtBarrier(page, scheme);
      await page.screenshot({
        path: path.join(outDir, `compare-390-${scheme}.png`),
        animations: 'disabled',
      });
      await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
      await page.screenshot({
        path: path.join(extraDir, `compare-390-${scheme}-bottom.png`),
        animations: 'disabled',
      });
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.getByRole('button', { name: '400 s', exact: true }).click();
      await page.getByRole('button', { name: '10x', exact: true }).click();
      await page.getByRole('button', { name: '400 s', exact: true }).hover();
      await page.screenshot({
        path: path.join(extraDir, `compare-390-${scheme}-pressed.png`),
        animations: 'disabled',
      });
    });
  }
});
