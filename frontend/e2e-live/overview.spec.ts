import fs from 'node:fs';
import { expect, test, type Page } from '@playwright/test';
import {
  API,
  LIVE,
  VIRTUAL_TIME,
  cancelAll,
  contrastViolations,
  killBackend,
  sessionsOf,
  startBackend,
} from './support/live';
import { watched } from './support/requests';
import {
  changeStored,
  databaseIsThere,
  neutralCode,
  newSession,
  vehicleUrl,
} from './support/vehicle';

/** The overview and the history, read by a person. */
interface Session {
  id: string;
  synthetic_code: string;
  vehicle_id: string;
  starting_version: string;
  target_version: string;
  runner_state: string;
  observed_outcome: string;
  sim_ms: number;
}
/** All stored sessions in the order of the server, in pages of another size than the page has. */
async function allSessions(): Promise<Session[]> {
  const all: Session[] = [];
  let next: string | null = '';
  while (next !== null) {
    const after: string = next === '' ? '' : `&cursor=${encodeURIComponent(next)}`;
    const page = (await (await fetch(`${API}/sessions?limit=200${after}`)).json()) as {
      items: Session[];
      next_cursor: string | null;
    };
    all.push(...page.items);
    next = page.next_cursor;
  }
  return all;
}
const over = (id: string) =>
  expect
    .poll(async () => (await sessionsOf([id]))[0].runner_state, { timeout: VIRTUAL_TIME })
    .toBe('FINISHED');
const figure = (page: Page, name: string) => page.locator(`[data-figure="${name}"] dd`);
const head = (page: Page, name: string) =>
  page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name, exact: true });
const pages = (page: Page, name: string) =>
  page
    .getByRole('navigation', { name: 'Pages of the history' })
    .getByRole('link', { name, exact: true });
const listed = (page: Page) =>
  page
    .locator('tr[data-session]')
    .evaluateAll((rows) => rows.map((row) => (row as HTMLElement).dataset.session!));
const HISTORY = `${LIVE}?view=history`;

test.afterEach(() => cancelAll());

test('the numbers are those of the stored sessions, readable at 1440 and at 390 px', async ({
  browser,
}) => {
  const ids = [];
  for (const scenario of ['healthy', 'actual_stall', 'missing_telemetry'])
    ids.push(await newSession(scenario, 'instant', undefined, neutralCode()));
  for (const id of ids) await over(id);
  const all = await allSessions();
  const count = (test: (one: Session) => boolean) => all.filter(test).length;
  const ended = (outcome: string) =>
    count((one) => one.runner_state === 'FINISHED' && one.observed_outcome === outcome);
  const [completed, failed] = [ended('COMPLETED'), ended('FAILED')];
  for (const width of [1440, 390]) {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    await page.goto(LIVE);
    await expect(figure(page, 'total')).toHaveText(String(all.length));
    for (const [name, number] of [
      ['vehicles', new Set(all.map((one) => one.vehicle_id)).size],
      ['completed', completed],
      ['failed', failed],
      ['unconfirmed', count((one) => one.runner_state === 'FINISHED') - completed - failed],
      ['cancelled', count((one) => one.runner_state === 'CANCELLED')],
      ['running', 0],
    ] as const)
      await expect(figure(page, name)).toHaveText(String(number));
    const ends = `of ${completed + failed} with a confirmed end`;
    const share = Number(((100 * completed) / (completed + failed)).toFixed(1));
    await expect(figure(page, 'completed-share')).toHaveText(`${share} %${ends}`);
    await expect(figure(page, 'median')).toContainText(/^\d+ sn = \d+$/);
    expect(await listed(page)).toEqual(all.slice(0, 10).map((one) => one.id));
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    const contrast = await contrastViolations(page);
    expect(contrast.violations).toEqual([]);
    expect(contrast.count).toBeGreaterThan(60);
    await page.goto(HISTORY);
    await expect(page.locator('tr[data-session]').first()).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    expect((await contrastViolations(page)).violations).toEqual([]);
    await page.close();
  }
});

test('an open finding leads to its vehicle, which has it', async ({ browser }) => {
  const id = await newSession('missing_telemetry', 'instant', undefined, neutralCode());
  await over(id);
  const page = await browser.newPage();
  await page.goto(LIVE);
  const rows = page.locator('[data-open-findings] tbody tr');
  const row = rows.filter({ has: page.locator(`a[href*="${id}"]`) });
  await expect(row).toContainText('No current reports');
  await row.getByRole('link').click();
  await expect(page).toHaveURL(vehicleUrl(id));
  await expect(page.locator('[data-finding="TELEMETRY_STALE"]')).toBeVisible();
  await page.getByRole('link', { name: 'To the overview' }).click();
  await expect(page).toHaveURL(LIVE);
  await expect(rows.first()).toBeVisible();
  await page.close();
});

test('while a session runs the numbers follow it; afterwards nothing is asked any more', async ({
  browser,
}) => {
  const page = await browser.newPage();
  let asked = 0;
  page.on('request', (one) => {
    if (one.url().endsWith('/api/v1/overview')) asked += 1;
  });
  const id = await newSession('healthy', 120);
  await page.goto(LIVE);
  await expect(figure(page, 'running')).toHaveText('1');
  const completed = Number(await figure(page, 'completed').textContent());
  await expect(figure(page, 'running')).toHaveText('0', { timeout: VIRTUAL_TIME });
  await expect(figure(page, 'completed')).toHaveText(String(completed + 1));
  await expect(page.locator(`tr[data-session="${id}"] [data-cell="outcome"]`)).toHaveText(
    'Completed',
  );
  expect(asked).toBeGreaterThan(1);
  const before = asked;
  await page.waitForTimeout(6_000);
  expect(asked).toBe(before);
  await page.close();
});

test('without a backend the old numbers stay, say how old they are, and come back alone', async ({
  browser,
}) => {
  await over(await newSession('healthy', 'instant'));
  const [page, late] = [await browser.newPage(), await browser.newPage()];
  await page.goto(LIVE);
  const total = (await figure(page, 'total').textContent())!;
  await killBackend();
  try {
    await page.getByRole('button', { name: 'Read again' }).click();
    const note = page.locator('.reading-note');
    await expect(note.getByRole('alert')).toContainText('What stands here is not current.');
    await expect(note.locator('[data-age]')).toHaveText(/^, \d+ s old$/);
    await expect(figure(page, 'total')).toHaveText(total);
    // Who comes now gets no number at all.
    await late.goto(LIVE);
    await expect(late.getByText('No connection to the backend')).toBeVisible();
    await expect(late.locator('[data-figure]')).toHaveCount(0);
    await late.goto(HISTORY);
    await expect(late.getByText('No connection to the backend')).toBeVisible();
  } finally {
    await startBackend();
  }
  await expect(page.locator('.reading-note').getByRole('alert')).toHaveCount(0, {
    timeout: 20_000,
  });
  await expect(late.locator('tr[data-session]').first()).toBeVisible({ timeout: 20_000 });
  await page.close();
  await late.close();
});

test('the database away: its words, the old numbers with their age, and back alone', async ({
  browser,
}) => {
  await over(await newSession('healthy', 'instant'));
  const [page, late] = [await browser.newPage(), await browser.newPage()];
  await page.goto(LIVE);
  const total = (await figure(page, 'total').textContent())!;
  const note = page.locator('.reading-note');
  databaseIsThere(false);
  try {
    await page.getByRole('button', { name: 'Read again' }).click();
    await expect(note.getByRole('alert')).toContainText('The database is unavailable.');
    await expect(note.locator('[data-age]')).toHaveText(/^, \d+ s old$/);
    await expect(figure(page, 'total')).toHaveText(total);
    await late.goto(LIVE);
    await expect(late.getByRole('alert')).toContainText('The database is unavailable.');
    await expect(late.locator('[data-figure]')).toHaveCount(0);
  } finally {
    databaseIsThere(true);
  }
  // Nobody presses a button.
  await expect(figure(late, 'total')).toHaveText(total, { timeout: 20_000 });
  await expect(note.getByRole('alert')).toHaveCount(0, { timeout: 20_000 });
  await page.close();
  await late.close();
});

test('each press on "Launch Demo Scenario" has a new code, and a double click has one', async ({
  browser,
}) => {
  const page = await browser.newPage();
  const codes: string[] = [];
  page.on('request', (one) => {
    const { pathname, searchParams } = new URL(one.url());
    if (pathname === '/lab.html') codes.push(searchParams.get('launch')!);
  });
  await page.goto(LIVE);
  const launch = page.getByRole('link', { name: 'Launch Demo Scenario' });
  await launch.dblclick();
  await expect(page).toHaveURL(/\/lab\.html\?launch=SYN-[0-9A-Z]{10}$/);
  expect(new Set(codes).size).toBe(1);
  await page.goBack();
  await launch.click();
  await expect(page).toHaveURL(/\/lab\.html/);
  await page.goBack();
  // By key, as a link is opened.
  await launch.focus();
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(/\/lab\.html/);
  expect(new Set(codes).size).toBe(3);

  // The page stays where it is when the lab opens beside it, and when Back restores it whole.
  await page.goBack();
  const offered = () => launch.getAttribute('href');
  for (const again of ['another tab', 'restored']) {
    const before = (await offered())!;
    if (again === 'another tab') {
      const beside = page.context().waitForEvent('page');
      await launch.click({ modifiers: ['ControlOrMeta'] });
      const lab = await beside;
      await expect(lab).toHaveURL(new RegExp(`${before.split('=')[1]}$`));
      await lab.close();
    } else {
      await page.evaluate(() =>
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })),
      );
    }
    await expect.poll(offered, { message: again }).not.toBe(before);
  }
  await page.close();
});

test('the history: every session once and in order, while new ones are added', async ({
  browser,
}) => {
  // Sixty sessions of the same moment: only their IDs give them an order.
  const send = async (path: string, body: object): Promise<string> => {
    const headers = { 'content-type': 'application/json' };
    const answer = await fetch(`${API}${path}`, {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
    });
    expect(answer.status).toBe(201);
    return ((await answer.json()) as { id: string }).id;
  };
  const vehicle = await send('/vehicles', {
    synthetic_code: neutralCode(),
    profile: 'synthetic-sedan-lr-v1',
    last_confirmed_version: 'SYN-1.4.0',
  });
  const scenario = (await (await fetch(`${API}/scenarios`)).json()).items[0].id as string;
  const add = async (count: number): Promise<void> => {
    for (let n = 0; n < count; n += 1)
      await send('/sessions', {
        vehicle_id: vehicle,
        scenario_id: scenario,
        target_version: 'SYN-1.5.0',
      });
  };
  await add(60);
  changeStored(
    `UPDATE runner.update_sessions SET created_at = (SELECT max(created_at) FROM runner.update_sessions) WHERE id IN (SELECT id FROM runner.update_sessions ORDER BY created_at DESC LIMIT 60)`,
  );
  const before = (await allSessions()).map((one) => one.id);
  const page = await browser.newPage();
  await page.goto(HISTORY);
  const first = page.locator('tr[data-session]').first();
  const seen: string[][] = [];
  const addresses: string[] = [];
  for (;;) {
    await expect(first).toBeVisible();
    await expect.poll(async () => seen.flat().includes((await listed(page))[0])).toBe(false);
    seen.push(await listed(page));
    addresses.push(page.url());
    if ((await pages(page, 'Older').count()) === 0) break;
    await add(3);
    await pages(page, 'Older').click();
  }
  expect(seen.length).toBeGreaterThan(2);
  expect(seen.flat()).toEqual(before);

  // Back by the page's own link, by the browser, and by the address alone.
  const shows = async (n: number): Promise<void> => {
    await expect(page).toHaveURL(addresses[n]);
    await expect.poll(() => listed(page)).toEqual(seen[n]);
  };
  await pages(page, 'Newer').click();
  await shows(seen.length - 2);
  await page.goBack();
  await shows(seen.length - 1);
  await page.goto(addresses[1]);
  await shows(1);
  // Who comes by the address has no page before; the newest one is always there.
  await expect(pages(page, 'Newer')).toHaveCount(0);
  await pages(page, 'Newest').click();
  await expect(page).toHaveURL(HISTORY);
  await expect.poll(async () => (await listed(page)).slice(0, 3)).not.toEqual(seen[0].slice(0, 3));
  await page.goto(`${HISTORY}&cursor=wrong`);
  await expect(page.getByText('There is no such page of the history')).toBeVisible();
  await page.close();
});

test('a row opens its vehicle, and its report is saved from the list and from the vehicle', async ({
  browser,
}) => {
  const id = await newSession('missing_telemetry', 'instant', undefined, neutralCode());
  await over(id);
  const window = await watched(browser, { acceptDownloads: true });
  const page = await window.context.newPage();
  await page.goto(HISTORY);
  const row = page.locator(`tr[data-session="${id}"]`);
  const stored = (await allSessions()).find((one) => one.id === id)!;
  await expect(row.locator('[data-cell="vehicle"]')).toHaveText(stored.synthetic_code);
  await expect(row.locator('[data-cell="runner"]')).toHaveText('Ended');
  await expect(row.locator('[data-cell="outcome"]')).toHaveText('Unconfirmed');
  await expect(row.locator('[data-cell="duration"]')).toHaveText(`${stored.sim_ms / 1000} s`);

  const save = async (button: ReturnType<Page['getByRole']>): Promise<string> => {
    const waiting = page.waitForEvent('download');
    await button.click();
    const file = await waiting;
    expect(file.suggestedFilename()).toContain(stored.synthetic_code);
    await expect(page.locator('.save-result')).toContainText(
      `saved as ${file.suggestedFilename()}`,
    );
    return fs.readFileSync(await file.path(), 'utf8');
  };
  const content = (json: string) => JSON.parse(json).content_sha256 as string;
  const fromList = content(await save(row.getByRole('button', { name: 'JSON' })));
  expect(await save(row.getByRole('button', { name: 'HTML' }))).toContain(fromList);
  // A click anywhere in the row, not only on its link.
  const box = (await row.locator('[data-cell="duration"]').boundingBox())!;
  await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
  await expect(page).toHaveURL(vehicleUrl(id));
  await expect(page.locator('h1')).toHaveText(stored.synthetic_code);
  expect(content(await save(page.getByRole('button', { name: 'JSON' })))).toBe(fromList);
  expect(await save(page.getByRole('button', { name: 'HTML' }))).toContain(fromList);
  expect(window.refused()).toEqual([]);
  await window.close();
});

test('overview and history by keyboard alone', async ({ browser }) => {
  const id = await newSession('healthy', 'instant', undefined, neutralCode());
  await over(id);
  const page = await browser.newPage();
  const tabTo = async (name: string): Promise<void> => {
    for (let n = 0; n < 60; n += 1) {
      await page.keyboard.press('Tab');
      const at = await page.evaluate(() => document.activeElement?.textContent?.trim());
      if (at === name) return;
    }
    throw new Error(`Tab never reached ${name}`);
  };
  await page.goto(LIVE);
  await expect(figure(page, 'total')).toBeVisible();
  await tabTo('Skip to the content');
  await page.keyboard.press('Enter');
  await tabTo('Launch Demo Scenario');
  await tabTo('Compare 50% Conditions');
  await tabTo('Read again');
  await tabTo(id);
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(vehicleUrl(id));
  await head(page, 'History').focus();
  await page.keyboard.press('Enter');
  await expect(page.locator(`tr[data-session="${id}"]`)).toBeVisible();
  await tabTo(id);
  const saved = page.waitForEvent('download');
  await page.keyboard.press('Tab');
  await page.keyboard.press('Enter');
  expect((await saved).suggestedFilename()).toMatch(/\.html$/);
  await page.close();
});
