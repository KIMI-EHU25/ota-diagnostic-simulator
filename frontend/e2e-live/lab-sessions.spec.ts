import { expect, test, type Page } from '@playwright/test';
import { API, LIVE, cancelAll, contrastViolations, sessionsOf } from './support/live';
import {
  at,
  backToKept,
  command,
  openLab,
  rememberingBrowser,
  sentBy,
  sql,
  watchReturn,
} from './support/lab';
import { neutralCode } from './support/vehicle';

/** The list of stored sessions below the preview: the way from the lab to each of them. */
test.afterEach(() => cancelAll());

const panel = (page: Page) => page.getByRole('region', { name: 'Sessions', exact: true });
const rows = (page: Page) => panel(page).locator('tr[data-session]');
const press = (page: Page, name: string) =>
  panel(page).getByRole('button', { name, exact: true }).click();
const listed = (page: Page) =>
  rows(page).evaluateAll((all) => all.map((row) => (row as HTMLElement).dataset.session!));
/** What the list says and carries, without the vehicle codes: those are data and may say anything. */
async function saidBesideCodes(page: Page): Promise<string> {
  let said = await panel(page).innerHTML();
  // The longest first: one code can be the beginning of another.
  for (const code of sql(
    'SELECT synthetic_code FROM observed.vehicles ORDER BY length(synthetic_code) DESC',
  ))
    said = said.replaceAll(code, 'CODE');
  return said;
}
const stored = () => sql('SELECT id FROM runner.update_sessions ORDER BY created_at DESC, id DESC');
/** Not the questions of the form, which reads 200 at a time, and not its command. */
const isList = ({ pathname, searchParams }: URL) =>
  pathname === '/api/v1/sessions' && !['200', null].includes(searchParams.get('limit'));

const post = async (path: string, body: object): Promise<string> => {
  const answer = await fetch(`${API}${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  expect(answer.status).toBe(201);
  return ((await answer.json()) as { id: string }).id;
};
/** Made and not started. */
async function make(code = neutralCode(), preset = 'healthy'): Promise<string> {
  const { items } = (await (await fetch(`${API}/scenarios`)).json()) as {
    items: { id: string; slug: string }[];
  };
  return post('/sessions', {
    vehicle_id: await post('/vehicles', {
      synthetic_code: code,
      profile: 'synthetic-sedan-lr-v1',
      last_confirmed_version: 'SYN-1.4.0',
    }),
    scenario_id: items.find(({ slug }) => slug === preset)!.id,
    target_version: 'SYN-1.5.0',
    speed: 1,
  });
}

test('ten at first, more with each press, in the order of the server, and each leads to its session', async ({
  browser,
}) => {
  const presets = ['healthy', 'actual_stall', 'stale_display', 'missing_telemetry'];
  await make(`SYN-stall-Preset-${neutralCode()}`);
  for (let n = 0; n < 22; n += 1) await make(neutralCode(), presets[n % 4]);
  const [newest, second, third] = stored();
  await command(second, 'start');
  await command(second, 'pause');
  await command(third, 'cancel');
  const lab = await openLab(browser);
  const { page } = lab;
  await expect.poll(() => listed(page)).toEqual(stored().slice(0, 10));
  await press(page, 'List more');
  await expect.poll(() => listed(page)).toEqual(stored().slice(0, 20));
  await press(page, 'List more');
  await expect.poll(() => listed(page)).toEqual(stored().slice(0, 30));

  // A new one comes by reading again, and none of those shown goes away.
  const added = await make();
  await press(page, 'Read again');
  await expect.poll(async () => (await listed(page))[0]).toBe(added);
  expect((await listed(page)).length).toBeGreaterThanOrEqual(23);
  while ((await listed(page)).length < stored().length) {
    const before = (await listed(page)).length;
    await press(page, 'List more');
    await expect.poll(async () => (await listed(page)).length).toBeGreaterThan(before);
  }
  expect(await listed(page)).toEqual(stored());
  await expect(panel(page).getByRole('button', { name: 'List more' })).toHaveCount(0);

  // The words of the control page, the virtual time, and the evaluation only after the end.
  const row = (id: string) => panel(page).locator(`tr[data-session="${id}"]`);
  await expect(row(newest)).toContainText(/Made, not started\s*0 s\s*After the end/);
  const { sim_ms } = (await sessionsOf([second]))[0];
  await expect(row(second)).toContainText(`Paused${sim_ms / 1000} s`);
  await expect(row(second).getByRole('link')).toHaveCount(1);
  await expect(row(third)).toContainText('Cancelled');
  await expect(row(third).getByRole('link', { name: /^Evaluation/ })).toHaveAttribute(
    'href',
    `evaluation.html?session=${third}`,
  );
  // Nothing in the list tells one preset from another, not even what only a pointer shows.
  expect(await saidBesideCodes(page)).not.toMatch(
    /healthy|stall|stale|telemetry|missing|preset|seed|fault/i,
  );

  expect(sentBy(lab)).toEqual([]);
  expect(lab.refused()).toEqual([]);
  await row(second).getByRole('link').click();
  await expect(page).toHaveURL(at(`/lab.html?session=${second}`));
  await expect(page.locator('[data-runner]')).toHaveAttribute('data-runner', 'OPERATOR_PAUSED');
  await lab.close();
});

test('it reads when it is opened, shown again and asked, and never by itself', async () => {
  const id = await make();
  const browser = await rememberingBrowser();
  const page = await (await browser.newContext()).newPage();
  let reads = 0;
  page.on('request', (one) => {
    if (isList(new URL(one.url()))) reads += 1;
  });
  const state = panel(page).locator(`tr[data-session="${id}"] td`).first();
  await page.goto(at('/lab.html'));
  await expect(state).toHaveText('Made, not started');
  await expect(panel(page).getByRole('status')).toHaveText(
    /^Read at \d\d:\d\d:\d\d, clock time\.$/,
  );
  await command(id, 'start');
  await page.waitForTimeout(3_000);
  expect(reads).toBe(1);
  await expect(state).toHaveText('Made, not started');

  // Another window in front, and this one again.
  const other = await page.context().newPage();
  await other.goto('about:blank');
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await expect(state).toHaveText('Running');
  await other.close();

  // Left, and brought back by the browser as it was.
  await watchReturn(page);
  await page.getByRole('link', { name: 'Overview' }).click();
  await page.waitForURL(LIVE);
  await command(id, 'pause');
  await backToKept(page);
  await expect(state).toHaveText('Paused');

  await command(id, 'cancel');
  await press(page, 'Read again');
  await expect(state).toHaveText('Cancelled');
  await browser.close();
});

test('no session yet, and a refusal, in words', async ({ browser }) => {
  const page = await browser.newPage();
  await page.route(isList, (route) => route.fulfill({ json: { items: [], next_cursor: null } }));
  await page.goto(at('/lab.html'));
  await expect(panel(page)).toContainText('No session has been made yet.');
  await expect(rows(page)).toHaveCount(0);
  await page.unroute(isList);
  const refusal = { code: 'DATABASE_UNAVAILABLE', message: 'x', request_id: 'x', details: {} };
  await page.route(isList, (route) => route.fulfill({ status: 503, json: refusal }));
  await press(page, 'Read again');
  await expect(panel(page).getByRole('status')).toContainText('The database does not answer');
  await page.close();
});

test('the list without an answer leaves the form, and the form without one leaves the list', async ({
  browser,
}) => {
  const id = await make();
  const page = await browser.newPage();
  const says = panel(page).getByRole('status');
  let open = (): void => undefined;
  const held = new Promise<void>((done) => (open = done));
  await page.route(isList, async (route) => {
    await held;
    await route.abort();
  });
  await page.goto(at('/lab.html'));
  await expect(says).toHaveText('The sessions are being read…');
  open();
  await expect(says).toHaveText(
    'The backend does not answer. So the sessions cannot be listed now.',
  );
  // The form works as ever.
  await page.getByRole('button', { name: 'Make the session' }).click();
  await page.waitForURL(/\?session=/);
  await page.goBack();
  await expect(says).toContainText('cannot be listed now');
  await page.unroute(isList);
  await press(page, 'Read again');
  await expect(rows(page).first()).toBeVisible();

  // An older list stays and says that it is old.
  await page.route(isList, (route) => route.abort());
  const before = await listed(page);
  await press(page, 'Read again');
  await expect(says).toHaveText(
    /^The backend does not answer\. The list is an older one\. Read at \d\d:\d\d:\d\d, clock time\.$/,
  );
  expect(await listed(page)).toEqual(before);
  await page.unroute(isList);

  await page.route('**/api/v1/scenarios*', (route) => route.abort());
  await page.goto(at('/lab.html'));
  await expect(page.getByRole('heading', { name: 'No connection to the backend' })).toBeVisible();
  await expect(panel(page).locator(`tr[data-session="${id}"]`)).toBeVisible();
  await page.close();
});

test('an older answer never replaces a newer one', async ({ browser }) => {
  const id = await make();
  const page = await browser.newPage();
  await page.goto(at('/lab.html'));
  const state = panel(page).locator(`tr[data-session="${id}"] td`).first();
  await expect(state).toHaveText('Made, not started');
  let send = (): void => undefined;
  const sent = new Promise<void>((done) => (send = done));
  let answered = false;
  let asked = false;
  await page.route(
    isList,
    async (route) => {
      const response = await route.fetch();
      asked = true;
      await sent;
      await route.fulfill({ response });
      answered = true;
    },
    { times: 1 },
  );
  await press(page, 'Read again');
  await expect.poll(() => asked).toBe(true);
  await command(id, 'cancel');
  await press(page, 'Read again');
  await expect(state).toHaveText('Cancelled');
  send();
  await expect.poll(() => answered).toBe(true);
  await page.waitForTimeout(500);
  await expect(state).toHaveText('Cancelled');
  await page.close();
});

test('on a phone and by keyboard alone', async ({ browser }) => {
  // The longest code that a vehicle can have, and the longest word for a state.
  const id = await make(`${neutralCode()}${'W'.repeat(50)}`);
  sql(
    `UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', pause_reason = 'BACKEND_RESTART' WHERE session_id = '${id}'`,
  );
  for (let n = 0; n < 11; n += 1) await make();
  const lab = await openLab(browser, '', 390);
  const { page } = lab;
  await expect(rows(page)).toHaveCount(10);
  const tabTo = async (name: string): Promise<void> => {
    for (let n = 0; n < 60; n += 1) {
      await page.keyboard.press('Tab');
      const now = await page.evaluate(() => {
        const one = document.activeElement!;
        const { outlineStyle, outlineWidth } = getComputedStyle(one);
        return { text: one.textContent, seen: outlineStyle !== 'none' && outlineWidth !== '0px' };
      });
      if (now.text !== name) continue;
      expect(now.seen).toBe(true);
      return;
    }
    throw new Error(`Tab never reached ${name}`);
  };
  await tabTo('List more');
  await page.keyboard.press('Enter');
  const long = panel(page).locator(`tr[data-session="${id}"]`);
  await expect(long).toContainText('Paused by an interruption');
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  const outside = await rows(page).evaluateAll(
    (all) => all.filter((row) => row.getBoundingClientRect().right > innerWidth).length,
  );
  expect(outside).toBe(0);
  // Only the code of a vehicle may be broken; every other word stands in one line.
  const broken = await panel(page)
    .locator('thead th, tbody td')
    .evaluateAll((cells) =>
      cells.flatMap((cell) => {
        const found: string[] = [];
        const texts = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
        for (let node = texts.nextNode(); node !== null; node = texts.nextNode()) {
          if (node.parentElement!.classList.contains('vh')) continue;
          for (const word of node.textContent!.matchAll(/\S+/g)) {
            const range = document.createRange();
            range.setStart(node, word.index);
            range.setEnd(node, word.index + word[0].length);
            if (new Set([...range.getClientRects()].map(({ top }) => Math.round(top))).size > 1)
              found.push(word[0]);
          }
        }
        return found;
      }),
    );
  expect(broken).toEqual([]);
  expect((await contrastViolations(page)).violations).toEqual([]);
  // The focus stays on the button; backwards from there is the last session of the list.
  await tabTo('Read again');
  await page.keyboard.press('Enter');
  const last = (await listed(page)).at(-1)!;
  for (let n = 0; n < 3; n += 1) {
    await page.keyboard.press('Shift+Tab');
    const to = await page.evaluate(() => (document.activeElement as HTMLAnchorElement).href ?? '');
    if (to.endsWith(`lab.html?session=${last}`)) break;
  }
  await page.keyboard.press('Enter');
  await expect(page).toHaveURL(at(`/lab.html?session=${last}`));
  await lab.close();
});
