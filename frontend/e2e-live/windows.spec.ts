import { expect, test, type BrowserContext, type Page } from '@playwright/test';
import {
  API,
  LIVE,
  VIRTUAL_TIME,
  cancelAll,
  chartPlaces,
  chartReports,
  contrastViolations,
  killBackend,
  openLive,
  runIds,
  sessionsOf,
  sleep,
  startBackend,
  startRun,
  storedOf,
} from './support/live';
import { RECORD_EVENTS, Tabs } from './support/tabs';

const ELSEWHERE = 'The live connection is in another window. Values here are not current.';
const TABLE = `document.querySelectorAll('th.vehicle-head').length === 3`;

test.afterEach(() => cancelAll());

/**
 * The streams that are open in all windows of one browser.  The pages tell the time of each
 * opening and closing themselves: events of two pages reach the test in no fixed order.
 */
async function countStreams(context: BrowserContext) {
  const told: { page: Page; change: number; at: number }[] = [];
  const now = (page?: Page): number =>
    told
      .filter((one) => page === undefined || one.page === page)
      .reduce((sum, { change }) => sum + change, 0);
  await context.exposeBinding('streamTold', ({ page }, change: number, at: number) => {
    if (!page.isClosed()) told.push({ page, change, at });
  });
  context.on('page', (page) =>
    page.once('close', () => told.push({ page, change: -now(page), at: Date.now() })),
  );
  await context.addInitScript(() => {
    const tell = (change: number) =>
      (window as unknown as { streamTold(change: number, at: number): void }).streamTold(
        change,
        Date.now(),
      );
    const real = window.fetch.bind(window);
    window.fetch = (input, init) => {
      if (String(input).includes('/stream?')) {
        tell(1);
        init!.signal!.addEventListener('abort', () => tell(-1));
      }
      return real(input, init);
    };
  });
  const most = (): number => {
    let open = 0;
    const inOrder = [...told].sort((a, b) => a.at - b.at || a.change - b.change);
    return Math.max(...inOrder.map(({ change }) => (open += change)));
  };
  return { now, most };
}
const link = (page: Page) => page.locator('.link-state');
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });

/** Press a button of the dock; the answer has to be there within 2 s. */
async function answered(page: Page, name: string): Promise<void> {
  await button(page, name).click();
  await expect(page.locator('.command-results')).toContainText(`${name}:`, { timeout: 2_000 });
  await expect(page.locator('.command-results')).not.toContainText('not confirmed');
}

async function atStop(page: Page): Promise<void> {
  await button(page, '120x').click();
  await expect(page.locator('.dock-state small')).toContainText('t = 600 s', {
    timeout: VIRTUAL_TIME,
  });
  await expect(page.locator('.dock-state b')).toHaveText('Paused');
}

const runners = async (ids: readonly string[]): Promise<string[]> =>
  (await sessionsOf(ids)).map(({ runner_state }) => runner_state);

async function setSpeed(id: string, speed: number): Promise<number> {
  const answer = await fetch(`${API}/sessions/${id}/speed`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ speed }),
  });
  return answer.status;
}

test('three windows of one browser, one visible: all load, Pause is answered, three streams', async () => {
  const tabs = await Tabs.start();
  try {
    const first = await tabs.open(LIVE);
    await first.press('Compare 50% Conditions');
    await first.until(TABLE, 12_000);
    await first.until(`document.querySelector('.link-state').innerText === 'Live link'`, 5_000);
    const run = await first.read<string>('location.href');
    const second = await tabs.open(run);
    await second.until(TABLE, 12_000);
    const third = await tabs.open(run, { background: true });
    await third.until(TABLE, 12_000);
    const seen = [];
    for (const tab of [first, second, third]) seen.push(await tab.read('document.visibilityState'));
    expect(seen).toEqual(['hidden', 'visible', 'hidden']);
    await expect.poll(() => tabs.streams.open.size).toBe(3);
    const pressed = Date.now();
    await second.press('Pause');
    await second.until(
      `document.querySelector('.command-results')?.innerText.includes('Pause:')`,
      2_000,
    );
    expect(Date.now() - pressed).toBeLessThan(2_000);
    expect(await second.text('.command-results')).not.toContain('not confirmed');
    await third.show();
    await third.until(`document.querySelector('.link-state').innerText === 'Live link'`, 5_000);
    await third.until(`document.querySelector('.dock-state b').innerText === 'Paused'`, 5_000);
    expect(await second.read('document.visibilityState')).toBe('hidden');
    expect(tabs.streams.open.size).toBe(3);
    expect(tabs.streams.most).toBe(3);
  } finally {
    await tabs.close();
  }
});

for (const runs of ['the same run', 'two different runs']) {
  test(`two visible windows, ${runs}: the words, "Continue here", a command in each`, async ({
    browser,
  }) => {
    const context = await browser.newContext();
    const streams = await countStreams(context);
    const errors: string[] = [];
    context.on('weberror', (error) => errors.push(error.error().message));
    const first = await context.newPage();
    await openLive(first);
    await startRun(first);
    const second = await context.newPage();
    if (runs === 'the same run') {
      await openLive(second, first.url());
    } else {
      await openLive(second);
      // the start page needs no streams and takes them from nobody
      await expect(button(second, 'Compare 50% Conditions')).toBeVisible();
      await sleep(300);
      await expect(link(first)).toHaveText('Live link');
      await startRun(second);
      expect(runIds(second)).not.toEqual(runIds(first));
    }
    await expect(link(first)).toContainText(ELSEWHERE);
    await expect(link(second)).toHaveText('Live link');
    await expect(first.locator('[data-not-current="true"]')).toHaveCount(1);
    await answered(first, 'Pause');
    await expect(first.locator('.dock-state b')).toHaveText('Paused');
    await expect(link(first)).toContainText(ELSEWHERE);
    if (runs === 'the same run') await answered(second, 'Play');
    else await answered(second, 'Pause');
    await button(first, 'Continue here').click();
    await expect(link(second)).toContainText(ELSEWHERE);
    await expect(link(first)).toHaveText('Live link');
    await expect(first.locator('[data-not-current="true"]')).toHaveCount(0);
    await expect(button(first, 'Continue here')).toHaveCount(0);
    await answered(second, 'Pause');
    expect(streams.now()).toBe(3);
    expect(streams.most()).toBe(3);
    expect(errors).toEqual([]);
    await context.close();
  });
}

test('the window with the streams is closed: the other takes over when it is used', async ({
  browser,
}) => {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const streams = await countStreams(context);
  const first = await context.newPage();
  await openLive(first);
  await startRun(first);
  await atStop(first);
  const second = await context.newPage();
  await openLive(second, first.url());
  await expect(link(first)).toContainText(ELSEWHERE);
  await expect(link(second)).toHaveText('Live link');
  // readable at the stop, where a check says "Failed", and not wider than a phone
  expect((await contrastViolations(first)).violations).toEqual([]);
  expect(await first.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  // using a window takes nothing from the one that has the streams
  await first.locator('h1').click();
  await sleep(800);
  await expect(link(first)).toContainText(ELSEWHERE);
  await second.close();
  await expect.poll(() => streams.now()).toBe(0);
  await expect(link(first)).toContainText(ELSEWHERE);
  await first.locator('h1').click();
  await expect(link(first)).toHaveText('Live link', { timeout: 3_000 });
  expect(streams.now()).toBe(3);
  expect(streams.most()).toBe(3);
  await context.close();
});

test('hidden for 20 s at 120x and over the stop: shown again, every stored event is there once', async () => {
  const tabs = await Tabs.start();
  try {
    const tab = await tabs.open(LIVE, { before: RECORD_EVENTS });
    await tab.press('Compare 50% Conditions');
    await tab.until(TABLE, 12_000);
    await tab.press('120x');
    await tab.until(
      `document.querySelector('.command-results')?.innerText.includes('120x')`,
      5_000,
    );
    const ids = new URL(await tab.read<string>('location.href')).searchParams
      .get('run')!
      .split(',');
    await tabs.open('about:blank');
    const hiddenAt = Date.now();
    await tab.until(`document.visibilityState === 'hidden'`, 2_000);
    await expect.poll(() => tabs.streams.open.size).toBe(0);
    const before = await tab.read<Record<string, number[]>>('asked');
    expect(ids.map((id) => before[id])).toEqual([[0], [0], [0]]);
    expect(await runners(ids)).toEqual(['RUNNING', 'RUNNING', 'RUNNING']);
    await expect
      .poll(() => runners(ids), { timeout: VIRTUAL_TIME })
      .toEqual(['OPERATOR_PAUSED', 'OPERATOR_PAUSED', 'OPERATOR_PAUSED']);
    // At the stop, however long the way there took; then over it, still hidden.
    await sleep(18_500 - (Date.now() - hiddenAt));
    // Slower from here: at 120x the run would end 4 s later, perhaps before it is shown again.
    for (const id of ids) expect(await setSpeed(id, 10)).toBe(200);
    for (const id of ids) await fetch(`${API}/sessions/${id}/resume`, { method: 'POST' });
    await expect
      .poll(async () => Math.min(...(await sessionsOf(ids)).map(({ sim_ms }) => sim_ms)), {
        intervals: [50],
        timeout: VIRTUAL_TIME,
      })
      .toBeGreaterThan(700_000);
    await sleep(20_100 - (Date.now() - hiddenAt));
    expect(Date.now() - hiddenAt).toBeGreaterThanOrEqual(20_000);
    expect(tabs.streams.open.size).toBe(0);
    expect(await runners(ids)).toContain('RUNNING');
    await tab.show();
    await tab.until(`document.querySelector('.link-state').innerText === 'Live link'`, 5_000);
    // Quickly to the end. A vehicle that has ended already refuses it.
    for (const id of ids) expect([200, 409]).toContain(await setSpeed(id, 120));
    await tab.until(`document.querySelector('.link-state').innerText === 'Ended'`, VIRTUAL_TIME);
    const received = await tab.read<Record<string, { event_id: number }[]>>('received');
    const asked = await tab.read<Record<string, number[]>>('asked');
    const places = await tab.read<Record<string, number[]>>(`(${chartPlaces.toString()})()`);
    for (const id of ids) {
      const stored = await storedOf(id);
      expect(asked[id]).toHaveLength(2);
      expect(asked[id][1]).toBeGreaterThan(0);
      expect(received[id]).toEqual(stored.events);
      expect(chartReports(places, stored)).toEqual(stored.reports);
    }
    expect(tabs.streams.most).toBe(3);
  } finally {
    await tabs.close();
  }
});

test('a command that is never answered is not confirmed after 10 s, and Repeat works', async ({
  browser,
}) => {
  const page = await browser.newPage();
  await openLive(page);
  await startRun(page);
  await button(page, '10x').click();
  await expect(page.locator('.command-results')).toContainText('Speed 10x:');
  let silent = 0;
  await page.route('**/pause', async (route) => {
    if (silent < 3) silent += 1;
    else await route.continue();
  });
  await button(page, 'Pause').click();
  await sleep(9_000);
  await expect(page.locator('.command-results')).toContainText('Speed 10x:');
  const lines = page.locator('.command-results li');
  await expect(lines.filter({ hasText: 'not confirmed' })).toHaveCount(3, { timeout: 3_000 });
  await expect(lines.first()).toContainText('No answer after 10 s.');
  await expect(page.locator('.dock-state b')).toHaveText('Running');
  await lines.first().getByRole('button', { name: 'Repeat' }).click();
  await expect(lines.filter({ hasText: 'done' })).toHaveCount(3);
  await expect(page.locator('.dock-state b')).toHaveText('Paused');
  await page.close();
});

test('killed backend at the stop: every text is readable while the values are not current', async ({
  browser,
}) => {
  const page = await browser.newPage();
  await openLive(page);
  await startRun(page);
  await atStop(page);
  await killBackend();
  await expect(link(page)).toContainText('Reconnecting', { timeout: 3_000 });
  await expect(page.locator('td[data-row="checks"]', { hasText: 'Failed' }).first()).toBeVisible();
  const contrast = await contrastViolations(page);
  await startBackend();
  expect(contrast.count).toBeGreaterThanOrEqual(150);
  expect(contrast.violations).toEqual([]);
  await expect(link(page)).toHaveText('Live link', { timeout: 20_000 });
  await expect(page.locator('.dock-state b')).toHaveText('Paused');
  await page.close();
});

test('three windows with the comparison and one with a vehicle: one set of streams, none after leaving', async ({
  browser,
}) => {
  const context = await browser.newContext();
  const streams = await countStreams(context);
  const first = await context.newPage();
  await openLive(first);
  const ids = await startRun(first);
  await button(first, '10x').click();
  const others = [await context.newPage(), await context.newPage()];
  for (const page of others) {
    await page.goto(first.url());
    await expect(link(page)).toHaveText('Live link');
  }
  const vehicle = await context.newPage();
  await vehicle.goto(`${LIVE}?session=${ids[0]}&run=${ids.join(',')}`);
  await expect(link(vehicle)).toHaveText('Live link');
  for (const page of [first, ...others]) await expect(link(page)).toContainText(ELSEWHERE);
  await expect.poll(() => streams.now()).toBe(1);
  // In the same window to the comparison and back: the streams of the view before are closed.
  await vehicle.getByRole('link', { name: 'Back to the comparison' }).click();
  await expect(vehicle.locator('th.vehicle-head')).toHaveCount(3);
  await expect(link(vehicle)).toHaveText('Live link');
  await expect.poll(() => streams.now()).toBe(3);
  await vehicle.getByRole('link', { name: 'In detail' }).first().click();
  await expect(vehicle.locator('h1')).toHaveText(/^SYN-/);
  await expect(link(vehicle)).toHaveText('Live link');
  await expect.poll(() => streams.now()).toBe(1);
  // After leaving no stream stays open, until another window is used.
  await vehicle.close();
  await expect.poll(() => streams.now()).toBe(0);
  await first.locator('h1').click();
  await expect(link(first)).toHaveText('Live link');
  expect(streams.now()).toBe(3);
  expect(streams.most()).toBe(3);
  await context.close();
});
