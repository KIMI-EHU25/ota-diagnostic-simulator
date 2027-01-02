import fs from 'node:fs';
import { expect, test, type Page } from '@playwright/test';
import { API, LIVE, VIRTUAL_TIME, cancelAll, sessionsOf } from './support/live';
import { watchHandover } from './support/handover';
import { at, command, sentBy, sessionsOfCode, sql, TOKEN } from './support/lab';
import { watched } from './support/requests';
import { vehicleUrl } from './support/vehicle';

/**
 * The demo as a person goes through it, from the real button to the evaluation.  What each page
 * does by itself has its tests in `launch`, `overview`, `lab` and `evaluation`.
 */
test.afterEach(() => cancelAll());

const launch = (page: Page) =>
  page.getByRole('link', { name: 'Launch Demo Scenario', exact: true });
const head = (page: Page, name: string) =>
  page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name, exact: true });
const figure = (page: Page, name: string) => page.locator(`[data-figure="${name}"] .number`);
const stored = (): number => Number(sql('SELECT count(*) FROM runner.update_sessions')[0]);

test('from the button to the evaluation: one session, and only its ID goes from page to page', async ({
  browser,
}) => {
  const window = await watched(browser, { acceptDownloads: true });
  const handover = await watchHandover(window.context);
  const page = await window.context.newPage();
  await page.goto(LIVE);
  // From the database: on an empty one the overview has no numbers yet.
  const failed = sql(
    "SELECT count(*) FROM observed.session_summaries WHERE observed_outcome = 'FAILED'",
  );
  const before = { failed: Number(failed[0]), stored: stored() };

  // 1. The button, and then the vehicle whose download stops.
  await launch(page).click();
  await page.waitForURL(/live\.html\?session=/);
  const id = new URL(page.url()).searchParams.get('session')!;
  // At 60x the finding is open for three seconds on the clock.  Somebody outside holds the
  // simulation there, so that the rest does not depend on the speed of the computer.
  await expect
    .poll(
      async () => {
        const { findings } = (await (await fetch(`${API}/sessions/${id}/diagnostics`)).json()) as {
          findings: { status: string }[];
        };
        return findings.map(({ status }) => status);
      },
      { timeout: VIRTUAL_TIME, intervals: [50] },
    )
    .toEqual(['OPEN']);
  expect(await command(id, 'pause')).toBe(200);
  const finding = page.locator('[data-finding="DOWNLOAD_STALLED"]');
  await expect(finding).toBeVisible();
  const code = (await page.locator('h1').textContent())!;
  expect(await handover.look(page, id)).toEqual([]);

  // 2. Back is the overview.  It has the finding, which leads to the same vehicle.
  await page.goBack();
  expect(page.url()).toBe(LIVE);
  const open = page
    .locator('[data-open-findings] tbody tr')
    .filter({ has: page.locator(`a[href*="${id}"]`) });
  await expect(open).toContainText('Download stalled');
  await open.getByRole('link', { name: code }).click();
  await expect(page).toHaveURL(vehicleUrl(id));
  await expect(finding).toBeVisible();
  expect(stored()).toBe(before.stored + 1);

  // 3. After the end: counted as failed, no longer open, in the history, and its report.
  expect(await command(id, 'resume')).toBe(200);
  await expect
    .poll(async () => (await sessionsOf([id]))[0].runner_state, { timeout: VIRTUAL_TIME })
    .toBe('FINISHED');
  await head(page, 'Overview').click();
  await expect(figure(page, 'failed')).toHaveText(String(before.failed + 1));
  await expect(open).toHaveCount(0);
  await head(page, 'History').click();
  const row = page.locator(`tr[data-session="${id}"]`);
  await expect(row.locator('[data-cell="vehicle"]')).toHaveText(code);
  await expect(row.locator('[data-cell="outcome"]')).toHaveText('Failed');
  const saving = page.waitForEvent('download');
  await row.getByRole('button', { name: 'JSON' }).click();
  const { content } = JSON.parse(fs.readFileSync(await (await saving).path(), 'utf8'));
  expect(content.session).toMatchObject({ id, synthetic_code: code, observed_outcome: 'FAILED' });
  expect(content.findings.map((one: { code: string }) => one.code)).toEqual(['DOWNLOAD_STALLED']);

  // 4. To the lab, the control of this session, and the truth beside the finding.
  await head(page, 'Lab').click();
  await expect(page.getByRole('heading', { level: 1, name: 'Lab' })).toBeVisible();
  await page
    .getByRole('region', { name: 'Sessions' })
    .getByRole('link', { name: code, exact: true })
    .click();
  await expect(page).toHaveURL(at(`/lab.html?session=${id}`));
  await expect(page.locator('[data-runner]')).toHaveAttribute('data-runner', 'FINISHED');
  await page.getByRole('link', { name: /^Evaluation/ }).click();
  await page.locator('input[type=password]').fill(TOKEN);
  await page.getByRole('button', { name: 'Show the truth' }).click();
  const beside = page.getByRole('row', { name: /What was injected, and what was found\?/ });
  await expect(beside).toContainText('The transfer stops.');
  await expect(beside).toContainText('Download stalled: opened at t = 520 s');
  await head(page, 'Overview').click();
  await expect(figure(page, 'failed')).toHaveText(String(before.failed + 1));
  expect(await handover.look(page, id, '/live.html')).toEqual([]);

  // 5. One session of this launch, one start, and nobody asked for what is not theirs.
  expect(sessionsOfCode(code)).toEqual([`${id} FINISHED`]);
  expect(stored()).toBe(before.stored + 1);
  expect(sentBy(window)).toEqual(['POST vehicles', 'POST sessions', 'POST start']);
  expect(window.refused()).toEqual([]);
  await window.close();
});

test('a double click on the button makes one session', async ({ browser }) => {
  const window = await watched(browser);
  const page = await window.context.newPage();
  await page.goto(LIVE);
  const before = stored();
  await launch(page).dblclick();
  await page.waitForURL(/live\.html\?session=/);
  await expect(page.locator('h1')).toHaveText(/^SYN-[0-9A-Z]{10}$/);
  // All sessions are counted, not those of one code: two presses could have two codes.
  expect(stored()).toBe(before + 1);
  expect(sentBy(window)).toEqual(['POST vehicles', 'POST sessions', 'POST start']);
  expect(window.refused()).toEqual([]);
  await window.close();
});
