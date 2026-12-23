import { expect, test } from '@playwright/test';

// Scaffold smoke test: the built page must load from the subpath it is served
// under, without console errors or requests to another host. The comparison
// page tests replace or extend this file.
test('the built page loads from a subpath without console errors or foreign requests', async ({
  page,
  baseURL,
}) => {
  const consoleErrors: string[] = [];
  const foreignRequests: string[] = [];
  const origin = new URL(baseURL ?? 'http://127.0.0.1:4173/ota-demo/').origin;

  page.on('console', (message) => {
    if (message.type() === 'error') {
      consoleErrors.push(message.text());
    }
  });
  page.on('pageerror', (error) => {
    consoleErrors.push(error.message);
  });
  page.on('request', (request) => {
    if (new URL(request.url()).origin !== origin) {
      foreignRequests.push(request.url());
    }
  });

  await page.goto('./');

  await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
  await expect(
    page.getByText(
      'Interactive replay of recorded diagnostic engine output using synthetic vehicle data.',
    ),
  ).toBeVisible();

  // Built assets are referenced relatively, so the same files work under any prefix.
  const html = await (await page.request.get(baseURL ?? './')).text();
  expect(html).toContain('./assets/');
  expect(html).not.toMatch(/(?:src|href)="\/assets\//);

  expect(consoleErrors).toEqual([]);
  expect(foreignRequests).toEqual([]);
});
