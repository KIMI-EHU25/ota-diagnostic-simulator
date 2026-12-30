import { expect, test } from '@playwright/test';

const WORDS = /^Loading the recorded comparison\. On a slow connection this takes a while/;

test('on a slow connection there are words before the style sheet and the program have come', async ({
  page,
}) => {
  let release = () => undefined as void;
  const arrived = new Promise<void>((resolve) => (release = resolve));
  await page.route('**/assets/**', async (route) => {
    await arrived;
    await route.continue();
  });
  await page.goto('./', { waitUntil: 'commit' });
  await expect(page.getByText(WORDS)).toBeVisible({ timeout: 5_000 });
  // Painted, not only there: a style sheet that holds the page back would prevent it.
  await expect
    .poll(() => page.evaluate(() => performance.getEntriesByName('first-contentful-paint').length))
    .toBe(1);
  release();
  await expect(page.locator('main[data-source-status="ready"]')).toBeVisible();
  await expect(page.getByText(WORDS)).toHaveCount(0);
});
