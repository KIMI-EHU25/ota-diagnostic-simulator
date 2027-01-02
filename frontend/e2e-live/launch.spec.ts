import { spawn } from 'node:child_process';
import { expect, test, type Browser, type Page } from '@playwright/test';
import {
  API,
  LIVE,
  VIRTUAL_TIME,
  cancelAll,
  contrastViolations,
  killBackend,
  startBackend,
} from './support/live';
import { watchHandover } from './support/handover';
import {
  at,
  backToKept,
  command,
  launchAddress,
  rememberingBrowser,
  scenarioOf,
  sentBy,
  sessionsOfCode,
  sql,
  watchReturn,
} from './support/lab';
import { watched } from './support/requests';
import { fact, newSession } from './support/vehicle';

/** "Launch Demo Scenario": whatever happens on the way, one address makes one session. */
test.afterEach(() => cancelAll());

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });
const arrived = (page: Page, timeout = 30_000) =>
  page.waitForURL(/live\.html\?session=/, { timeout });
const idOf = (page: Page) => new URL(page.url()).searchParams.get('session')!;
/** From the overview by a link, so that there is something to go back to. */
async function press(page: Page, url: string): Promise<void> {
  await page.goto(LIVE);
  await page.evaluate((to) => location.assign(to), url).catch(() => undefined);
}
async function open(browser: Browser) {
  const window = await watched(browser);
  const page = await window.context.newPage();
  return { window, page, ...launchAddress() };
}
const one = (code: string, state = 'RUNNING') => {
  const found = sessionsOfCode(code);
  expect(found).toHaveLength(1);
  expect(found[0].split(' ')[1]).toBe(state);
  return found[0].split(' ')[0];
};

test('launched once: preset A, seed 42, 60x, and the download stops before the eyes of the person', async ({
  browser,
}) => {
  const { window, page, code, url } = await open(browser);
  const handover = await watchHandover(window.context);
  await press(page, url);
  await arrived(page);
  const id = idOf(page);
  expect(id).toBe(one(code));
  expect(scenarioOf(id)).toBe('actual_stall 42');
  expect(sentBy(window)).toEqual(['POST vehicles', 'POST sessions', 'POST start']);
  await expect(page.locator('h1')).toHaveText(code);
  await expect(page.locator('[data-run]')).toHaveText(/^Running\. Requested 60x, /);
  // First bytes arrive, then none, then the engine says so.
  await expect(fact(page, 'throughput')).toContainText('10 Mbps', { timeout: VIRTUAL_TIME });
  await expect(fact(page, 'throughput')).toContainText('0 Mbps', { timeout: VIRTUAL_TIME });
  await expect(page.locator('.finding')).toHaveCount(1, { timeout: VIRTUAL_TIME });
  await expect(page.locator('.finding')).toContainText(/Download stalled/i);
  // Nothing of the lab came over; Back is the overview, and it starts nothing.
  expect(await handover.look(page, id)).toEqual([]);
  await page.goBack();
  expect(page.url()).toBe(LIVE);
  await page.goForward();
  await expect(page.locator('h1')).toHaveText(code);
  one(code, sessionsOfCode(code)[0].split(' ')[1]);
  expect(window.refused()).toEqual([]);
  await window.close();
});

test('a double click, and a second window with the same address', async ({ browser }) => {
  const { window, page, code, url } = await open(browser);
  const second = await window.context.newPage();
  await page.goto(LIVE);
  await second.goto(LIVE);
  await page.evaluate((to) => {
    const link = Object.assign(document.createElement('a'), { href: to, textContent: 'Launch' });
    document.body.append(link);
  }, url);
  await Promise.all([
    page.getByRole('link', { name: 'Launch', exact: true }).dblclick(),
    second.goto(url).catch(() => undefined),
  ]);
  await Promise.all([arrived(page), arrived(second)]);
  const id = one(code);
  expect([idOf(page), idOf(second)]).toEqual([id, id]);
  expect(sentBy(window).filter((line) => line === 'POST sessions')).toHaveLength(1);
  await window.close();
});

for (const [line, when] of [
  ['POST vehicles', 'before'],
  ['POST vehicles', 'after'],
  ['POST sessions', 'before'],
  ['POST sessions', 'after'],
  ['POST start', 'before'],
  ['POST start', 'after'],
] as const)
  test(`the answer to ${line} is lost ${when} it is done`, async ({ browser }) => {
    const { window, page, code, url } = await open(browser);
    window.lose(line, when);
    await press(page, url);
    await arrived(page);
    expect(idOf(page)).toBe(one(code));
    await window.close();
  });

test('a reload in the middle, at each step', async ({ browser }) => {
  for (const step of ['POST vehicles', 'POST sessions', 'POST start']) {
    const { window, page, code, url } = await open(browser);
    const sent = page.waitForRequest(
      (request) => `${request.method()} ${request.url().split('/').at(-1)}` === step,
    );
    await press(page, url);
    await sent;
    await page.reload().catch(() => undefined);
    await arrived(page);
    expect(idOf(page)).toBe(one(code));
    await window.close();
  }
});

test('a launch that was interrupted after the vehicle, opened in two windows at once', async ({
  browser,
}) => {
  const { window, page, code, url } = await open(browser);
  // Neither window can know whether the session of the interrupted launch is still on its way,
  // so both look for ten seconds.  Only one of them may make it then.
  const made = await fetch(`${API}/vehicles`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      synthetic_code: code,
      profile: 'synthetic-sedan-lr-v1',
      last_confirmed_version: 'SYN-1.4.0',
    }),
  });
  expect(made.status).toBe(201);
  const second = await window.context.newPage();
  await Promise.all([page.goto(url), second.goto(url)]);
  await Promise.all([arrived(page), arrived(second)]);
  const id = one(code);
  expect([idOf(page), idOf(second)]).toEqual([id, id]);
  await window.close();
});

/**
 * Another transaction holds the lock that making a session needs.  Reads are not touched by it, so
 * the page cannot see that its request still waits.  This is longer than the page looks.
 */
for (const way of ['the person presses "Try again"', 'the page is reloaded in the middle'])
  test(`making a session is held up for 24 s, and ${way}: one session`, async ({ browser }) => {
    const { window, page, code, url } = await open(browser);
    const holder = spawn('psql', [
      process.env.OTA_MIGRATION_DATABASE_URL!.replace('+asyncpg', ''),
      '-XAtq',
      '-c',
      "BEGIN; SELECT pg_advisory_xact_lock(x'4F54415F4C494D49'::bigint); SELECT pg_sleep(24); COMMIT",
    ]);
    const released = new Promise((done) => holder.on('close', done));
    await expect
      .poll(() => sql("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted")[0])
      .toBe('2');
    await press(page, url);
    if (way.includes('reloaded')) {
      await expect.poll(() => sentBy(window)).toContain('POST sessions');
      await page.reload();
    }
    const again = button(page, 'Try again');
    for (;;) {
      await Promise.race([
        arrived(page, VIRTUAL_TIME),
        again.waitFor({ timeout: VIRTUAL_TIME }).catch(() => undefined),
      ]);
      if (page.url().includes('live.html')) break;
      await expect(page.getByRole('alert')).toContainText('the result is not known');
      expect(sessionsOfCode(code)).toEqual([]);
      await again.click();
      await expect(again).toHaveCount(0);
    }
    await released;
    // Whatever was still waiting has its turn now.
    await page.waitForTimeout(3_000);
    expect(idOf(page)).toBe(one(code));
    await window.close();
  });

test('Back and Forward to a launch that did not end start nothing until the person says so', async ({
  browser,
}) => {
  const { window, page, code, url } = await open(browser);
  await killBackend();
  await press(page, url);
  await expect(page.getByRole('alert')).toContainText('nobody knows how far the launch came');
  await page.getByRole('link', { name: 'Back to the overview' }).click();
  await page.waitForURL(LIVE);
  await startBackend();
  await page.goBack();
  await expect(page.getByText('nothing was started by that')).toBeVisible();
  await page.waitForTimeout(1_000);
  expect(sessionsOfCode(code)).toEqual([]);
  await page.goForward();
  await page.waitForURL(LIVE);
  await page.goBack();
  await button(page, 'Go on with the launch').click();
  await arrived(page);
  expect(idOf(page)).toBe(one(code));
  await window.close();
});

test('out of the browser’s memory of pages: what was under way has ended and starts nothing', async () => {
  const browser = await rememberingBrowser();
  const context = await browser.newContext();
  const page = await context.newPage();
  const { code, url } = launchAddress();
  await killBackend();
  await press(page, url);
  await expect(page.getByRole('alert')).toBeVisible();
  await watchReturn(page);
  await page.getByRole('link', { name: 'Back to the overview' }).click();
  await page.waitForURL(LIVE);
  await startBackend();
  await backToKept(page);
  await expect(page.getByText('nothing was started by that')).toBeVisible();
  await page.waitForTimeout(1_000);
  expect(sessionsOfCode(code)).toEqual([]);
  await button(page, 'Go on with the launch').click();
  await arrived(page);
  expect(idOf(page)).toBe(one(code));
  await browser.close();
});

test('the backend is killed after the session was made and comes back: the same session goes on', async ({
  browser,
}) => {
  const { window, page, code, url } = await open(browser);
  // The server dies between the session and its start.
  await page.route('**/start', async (route) => {
    await killBackend();
    await route.continue();
  });
  await press(page, url);
  await expect(page.getByRole('alert')).toContainText('nobody knows how far the launch came');
  await page.unroute('**/start');
  await startBackend();
  one(code, 'CREATED');
  await button(page, 'Try again').click();
  await arrived(page);
  expect(idOf(page)).toBe(one(code));
  // Once more, now while it runs: it waits for a person, and the launch does not resume it.
  await killBackend();
  await startBackend();
  await page.goto(url);
  await arrived(page);
  expect(idOf(page)).toBe(one(code, 'RESTART_PAUSED'));
  await window.close();
});

test('ten sessions are running: the start is refused, the one session waits, the next try starts it', async ({
  browser,
}) => {
  const running: string[] = [];
  for (let index = 0; index < 10; index += 1) running.push(await newSession('healthy', 1));
  const { window, page, code, url } = await open(browser);
  await press(page, url);
  await expect(page.getByRole('alert')).toContainText('10 sessions are running');
  await expect(page.locator('.running-list a')).toHaveCount(10);
  one(code, 'CREATED');
  await button(page, 'Try again').click();
  await expect(page.getByRole('alert')).toContainText('10 sessions are running');
  one(code, 'CREATED');
  await command(running[0], 'cancel');
  await button(page, 'Try again').click();
  await arrived(page);
  expect(idOf(page)).toBe(one(code));
  await window.close();
});

test('the store of sessions is full: a clear sentence and no session', async ({ browser }) => {
  // One of its own: a limit of none at all is not accepted by the server.
  await newSession('healthy', 1);
  const stands = sql('SELECT count(*) FROM runner.update_sessions')[0];
  await killBackend();
  await startBackend({ OTA_MAX_SESSIONS: stands });
  const { window, page, code, url } = await open(browser);
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 800 });
    await press(page, url);
    await expect(page.getByRole('alert')).toContainText(`${stands} sessions are stored`);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      width,
    );
    expect((await contrastViolations(page)).violations).toEqual([]);
  }
  expect(sessionsOfCode(code)).toEqual([]);
  await killBackend();
  await startBackend();
  await button(page, 'Try again').click();
  await arrived(page);
  expect(idOf(page)).toBe(one(code));
  await window.close();
});

test('an address that is not a launch starts nothing', async ({ browser }) => {
  const window = await watched(browser);
  const page = await window.context.newPage();
  for (const search of ['?launch=SYN-STALL', '?launch=', '?launch=SYN-0A1B2C3D4E&preset=A']) {
    await page.goto(at(`/lab.html${search}`));
    await expect(
      page.getByRole('heading', { name: 'This is not an address of the lab' }),
    ).toBeVisible();
  }
  expect(sentBy(window)).toEqual([]);
  await window.close();
});
