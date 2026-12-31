import fs from 'node:fs';
import path from 'node:path';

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

function builtFiles(directory: string): string[] {
  return fs.readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(directory, entry.name);
    return entry.isDirectory() ? builtFiles(full) : [full];
  });
}

test('the built page contains no ground-truth route or evaluator token and never asks for it', async ({
  page,
}) => {
  // The static build is what is served: no route, header or environment name may exist.
  const forbidden = ['ground-truth', 'X-Evaluator-Token', 'OTA_EVALUATOR_TOKEN'];
  const files = builtFiles(path.resolve(process.cwd(), 'dist'));
  expect(files.length).toBeGreaterThan(0);
  for (const file of files) {
    const text = fs.readFileSync(file, 'utf8');
    for (const word of forbidden) {
      expect(text, `${file} contains ${word}`).not.toContain(word);
    }
  }

  // Playing the page (start, pause, then the end that requests part 2) never asks for truth.
  const requested: string[] = [];
  page.on('request', (request) => requested.push(new URL(request.url()).pathname));
  // The clock is held, so the replay cannot come to its end before Pause is pressed.
  await page.clock.install({ time: new Date('2026-01-01T00:00:00Z') });
  await page.goto('./');
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
  await page.clock.pauseAt(new Date('2026-01-01T01:00:00Z'));
  await page.getByRole('button', { name: 'Play', exact: true }).click();
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'playing');
  await page.clock.runFor(500);
  await page.getByRole('button', { name: 'Pause', exact: true }).click();
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'paused');
  await page.getByRole('button', { name: 'End', exact: true }).click();
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'ended');
  expect(requested.filter((url) => url.includes('ground-truth'))).toEqual([]);
});
