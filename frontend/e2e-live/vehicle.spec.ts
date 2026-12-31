import { expect, test } from '@playwright/test';
import {
  API,
  LIVE,
  VIRTUAL_TIME,
  cancelAll,
  contrastViolations,
  openLive,
  sessionsOf,
  startRun,
  storedOf,
} from './support/live';
import { fact, newSession, requestsOf, vehicleUrl } from './support/vehicle';

test.afterEach(cancelAll);

test('from the head of a column to one vehicle and back to the same run', async ({ browser }) => {
  const page = await browser.newPage();
  await openLive(page);
  const ids = await startRun(page);
  const head = page.locator('th.vehicle-head').nth(1);
  const code = (await head.getAttribute('data-vehicle'))!;
  await head.getByRole('link', { name: 'In detail' }).click();
  await expect(page.locator('h1')).toHaveText(code);
  const search = new URL(page.url()).searchParams;
  expect(search.get('session')).toBe(ids[1]);
  expect(search.get('run')).toBe(ids.join(','));
  await expect(page.locator('.link-state')).toHaveText('Live link');
  await expect(page.locator('[data-run]')).toHaveText(/^Running\. Requested 60x, /);
  await page.getByRole('link', { name: 'Back to the comparison' }).click();
  await expect(page.locator('th.vehicle-head')).toHaveCount(3);
  expect(new URL(page.url()).searchParams.get('run')).toBe(ids.join(','));
  // The browser's own way back and forward shows the same two views.
  await page.goBack();
  await expect(page.locator('h1')).toHaveText(code);
  await page.goForward();
  await expect(page.locator('th.vehicle-head')).toHaveCount(3);
  await page.close();
});

test('a session that is not there gives one clear sentence and no state', async ({ browser }) => {
  const page = await browser.newPage();
  const log = requestsOf(page);
  await page.goto(vehicleUrl('00000000-0000-4000-8000-000000000000'));
  await expect(page.getByRole('alert')).toContainText(
    'There is no session with this address on this backend.',
  );
  await expect(page.locator('[data-fact], [data-assessment]')).toHaveCount(0);
  expect(new Set(log)).toEqual(new Set(['GET diagnostics']));
  await page.goto(`${LIVE}?session=nonsense`);
  await expect(page.getByRole('heading', { name: 'The address is not a run' })).toBeVisible();
  await page.close();
});

test('the values of a stalled vehicle, readable, also on a phone', async ({ browser }) => {
  const id = await newSession('actual_stall', 'instant');
  await expect
    .poll(async () => (await sessionsOf([id]))[0].runner_state, { timeout: VIRTUAL_TIME })
    .toBe('FINISHED');
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await expect(fact(page, 'received')).toContainText('50 %');
  await expect(fact(page, 'throughput')).toContainText('0 Mbps');
  await expect(fact(page, 'stage')).toContainText('Failed');
  await expect(page.locator('.stages li')).toHaveText([
    /^Idle/,
    /^Update available/,
    /^Precheck/,
    /^Connecting/,
    /^Downloading ?first reported at t = 0 s$/,
    /^Failed ?first reported at t = 700 s$/,
  ]);
  const policy = (await (await fetch(`${API}/sessions/${id}/diagnostics`)).json()).policy;
  await expect(page.locator('[data-policy="hash"]')).toHaveText(policy.hash);
  await expect(page.locator('[data-setting]')).toHaveCount(
    Object.keys(policy.parameters).filter(
      (name) => !/^(policy_id|profile|version|schema_version)$/.test(name),
    ).length,
  );
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  const contrast = await contrastViolations(page);
  expect(contrast.violations).toEqual([]);
  expect(contrast.count).toBeGreaterThan(80);
  await page.close();
});

test('looking changes nothing: no command, no new event, no new session, no new owner', async ({
  browser,
}) => {
  const id = await newSession('actual_stall', 'instant');
  await expect
    .poll(async () => (await sessionsOf([id]))[0].runner_state, { timeout: VIRTUAL_TIME })
    .toBe('FINISHED');
  const everything = async () => ({
    sessions: (await (await fetch(`${API}/sessions?limit=200`)).json()).items,
    events: (await storedOf(id)).events,
    ready: await (await fetch(`${API}/health/ready`)).json(),
  });
  const before = await everything();
  const page = await browser.newPage();
  const log = requestsOf(page);
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await page.reload();
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await page.getByRole('link', { name: 'To the live comparison' }).click();
  await expect(page.getByRole('button', { name: 'Compare 50% Conditions' })).toBeVisible();
  await page.close();
  expect(log.length).toBeGreaterThan(0);
  expect(log.filter((line) => !line.startsWith('GET '))).toEqual([]);
  expect(await everything()).toEqual(before);
});
