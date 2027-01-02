import fs from 'node:fs';
import { expect, test, type Browser, type Page } from '@playwright/test';
import {
  LIVE,
  VIRTUAL_TIME,
  cancelAll,
  contrastViolations,
  killBackend,
  sessionsOf,
  startBackend,
} from './support/live';
import { watchHandover } from './support/handover';
import { at, backToKept, openLab, rememberingBrowser, TOKEN, watchReturn } from './support/lab';
import { watched } from './support/requests';
import { neutralCode, newSession } from './support/vehicle';

/** The evaluation: the truth behind a token, which is typed, sent once and forgotten. */
const ended: Record<string, string> = {};
test.beforeAll(async () => {
  for (const slug of ['healthy', 'actual_stall', 'missing_telemetry'])
    ended[slug] = await newSession(slug, 'instant', undefined, neutralCode());
  await expect
    .poll(
      async () => (await sessionsOf(Object.values(ended))).map((one) => one.runner_state).join(),
      { timeout: VIRTUAL_TIME },
    )
    .toBe('FINISHED,FINISHED,FINISHED');
});
test.afterEach(() => cancelAll());

const address = (id: string) => at(`/evaluation.html?session=${id}`);
const field = (page: Page) => page.locator('input[type=password]');
const show = (page: Page) => page.getByRole('button', { name: 'Show the truth' });
const truth = (page: Page) => page.locator('[data-truth]');
async function look(page: Page, token = TOKEN): Promise<void> {
  await field(page).fill(token);
  await show(page).click();
}
async function open(browser: Browser, id: string, width = 1440) {
  const window = await watched(browser, { viewport: { width, height: 900 } });
  const page = await window.context.newPage();
  await page.goto(address(id));
  return { window, page };
}

test('truth and diagnosis beside each other, and what the engine could not know', async ({
  browser,
}) => {
  for (const [slug, width, lines] of [
    [
      'actual_stall',
      1440,
      [
        'Failed at t = 700 s, reason: Transfer timeout',
        't = 400 s to t = 700 s',
        'opened at t = 520 s',
        '120 s after the fault began',
        'That the transfer itself stopped',
      ],
    ],
    [
      'missing_telemetry',
      390,
      [
        'Completed at t = 1055 s',
        'Unconfirmed: no final report',
        'the last report is from t = 400 s',
        'Stages that no report named: Verifying',
      ],
    ],
    ['healthy', 390, ['No fault', 'No finding', 'every stage was reported']],
  ] as const) {
    const { window, page } = await open(browser, ended[slug], width);
    await expect(field(page)).toBeVisible();
    await expect(truth(page)).toHaveCount(0);
    await look(page);
    for (const line of lines) await expect(truth(page)).toContainText(line);
    const wide = await page.evaluate(() => document.documentElement.scrollWidth);
    expect(wide).toBeLessThanOrEqual(width);
    expect((await contrastViolations(page)).violations).toEqual([]);
    expect(window.refused()).toEqual([]);
    expect(window.asked().filter(({ method }) => method !== 'GET')).toEqual([]);
    await window.close();
  }
});

/** Every place in the browser where the token could have been left. */
const places = (page: Page) =>
  page.evaluate(() =>
    [
      location.href,
      document.title,
      document.cookie,
      window.name,
      JSON.stringify(history.state),
      JSON.stringify(Object.entries(localStorage)),
      JSON.stringify(Object.entries(sessionStorage)),
      document.documentElement.outerHTML,
      ...[...document.querySelectorAll('input')].map((one) => one.value),
    ].join('\n'),
  );

test('the token goes into one header and stays nowhere', async ({ browser }) => {
  const { window, page } = await open(browser, ended.actual_stall);
  const said: string[] = [];
  const headers: string[] = [];
  page.on('console', (one) => said.push(one.text()));
  page.on('pageerror', (one) => said.push(one.message));
  page.on('request', (request) => {
    for (const [name, value] of Object.entries(request.headers()))
      if (value.includes(TOKEN)) headers.push(`${request.url().split('/').at(-1)} ${name}`);
  });
  // Nothing for the password memory of a browser: no form, no name, a code for one use.
  await expect(field(page)).toHaveAttribute('autocomplete', 'one-time-code');
  expect(
    await field(page).evaluate((one) => [(one as HTMLInputElement).form, one.getAttribute('name')]),
  ).toEqual([null, null]);
  await look(page);
  await expect(truth(page)).toBeVisible();
  expect(headers).toEqual(['ground-truth x-evaluator-token']);
  expect(await places(page)).not.toContain(TOKEN);
  await look(page, `${TOKEN}-wrong`);
  await expect(page.getByRole('alert')).toBeVisible();
  expect(await places(page)).not.toContain(TOKEN);
  expect(
    window
      .asked()
      .map(({ url }) => url)
      .join(),
  ).not.toContain(TOKEN);
  expect(said.join('\n')).not.toContain(TOKEN);
  expect(fs.readFileSync(process.env.BACKEND_LOG!, 'utf8')).not.toContain(TOKEN);
  await window.close();
});

test('words for each refusal, and nothing of an earlier answer stays visible', async ({
  browser,
}) => {
  const { window, page } = await open(browser, ended.actual_stall);
  const alert = page.getByRole('alert');
  const refuses = async (token: string, words: string | RegExp) => {
    await look(page);
    await expect(truth(page)).toBeVisible();
    await look(page, token);
    await expect(alert).toContainText(words);
    await expect(truth(page)).toHaveCount(0);
    expect(await page.locator('main').innerText()).not.toMatch(/Transfer timeout|400 s|Preset/);
  };
  await refuses('', 'Type the token of the evaluator first.');
  await refuses('with a space', 'without spaces');
  await refuses('größer', 'signs of ASCII');
  await refuses('wrong', /The server refused\. Either the token is wrong, or no token is set up/);

  await look(page);
  await expect(truth(page)).toBeVisible();
  await killBackend();
  await look(page);
  await expect(alert).toContainText('The backend does not answer.');
  await expect(truth(page)).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole('heading', { name: 'No connection to the backend' })).toBeVisible();

  // A server without a token refuses every one, and an empty one as well.
  await startBackend({ OTA_EVALUATOR_TOKEN: '' });
  await page.getByRole('button', { name: 'Try again' }).click();
  await look(page);
  await expect(alert).toContainText('no token is set up on this server');
  await expect(truth(page)).toHaveCount(0);
  await killBackend();
  await startBackend();

  const running = await newSession('healthy', 1, undefined, neutralCode());
  await page.goto(address(running));
  await expect(page.getByRole('heading', { name: 'The session has not ended' })).toBeVisible();
  await expect(field(page)).toHaveCount(0);
  await cancelAll();
  await page.getByRole('button', { name: 'Look again' }).click();
  await look(page);
  await expect(truth(page)).toContainText('before the update came to an end');
  await page.goto(address('00000000-0000-4000-8000-000000000000'));
  await expect(page.getByRole('heading', { name: 'There is no such session' })).toBeVisible();
  await page.goto(at('/evaluation.html'));
  await expect(
    page.getByRole('heading', { name: 'This is not an address of the evaluation' }),
  ).toBeVisible();
  expect(window.refused()).toEqual([]);
  await window.close();
});

test('leaving clears the page, also when the browser keeps it and brings it back', async () => {
  const browser = await rememberingBrowser();
  const page = await (await browser.newContext()).newPage();
  await page.goto(address(ended.actual_stall));
  await look(page);
  await expect(truth(page)).toBeVisible();
  await field(page).fill('half typed');
  await watchReturn(page);
  // What the browser puts away, looked at after the page has done its own work.
  await page.evaluate(() =>
    window.addEventListener('pagehide', () =>
      Object.assign(window, { putAway: document.querySelector('main')!.innerHTML }),
    ),
  );
  await page.getByRole('link', { name: 'Overview' }).click();
  await page.waitForURL(LIVE);
  await backToKept(page);
  expect(await page.evaluate(() => (window as unknown as { putAway: string }).putAway)).toBe('');
  await expect(field(page)).toBeVisible();
  await expect(field(page)).toHaveValue('');
  await expect(truth(page)).toHaveCount(0);
  await look(page);
  await expect(truth(page)).toBeVisible();
  await browser.close();
});

test('an answer that comes after the page was left is not shown', async () => {
  const browser = await rememberingBrowser();
  const page = await (await browser.newContext()).newPage();
  await page.goto(address(ended.actual_stall));
  let asked = (): void => undefined;
  const isAsked = new Promise<void>((done) => (asked = done));
  await page.route('**/ground-truth', async (route) => {
    asked();
    await new Promise((done) => setTimeout(done, 700));
    await route.continue().catch(() => undefined);
  });
  await look(page);
  await isAsked;
  await page.getByRole('link', { name: 'Overview' }).click();
  await page.waitForURL(LIVE);
  await page.evaluate(() => setTimeout(() => history.back()));
  await expect(field(page)).toBeVisible();
  await page.waitForTimeout(1_200);
  await expect(truth(page)).toHaveCount(0);
  await browser.close();
});

test('by keyboard alone, from the lab to the truth and back to the overview', async ({
  browser,
}) => {
  const lab = await openLab(browser, `?session=${ended.actual_stall}`);
  const { page } = lab;
  const handover = await watchHandover(lab.context);
  const tabTo = async (name: RegExp) => {
    for (let index = 0; index < 40; index += 1) {
      await page.keyboard.press('Tab');
      const text = await page.evaluate(() => {
        const one = document.activeElement as HTMLInputElement;
        return one.type === 'password' ? 'the token' : (one.textContent ?? '');
      });
      if (name.test(text)) return;
    }
    throw new Error(`Tab never reached ${name}`);
  };
  await expect(page.getByRole('link', { name: /^Evaluation/ })).toBeVisible();
  await tabTo(/^Evaluation/);
  await page.keyboard.press('Enter');
  await expect(field(page)).toBeVisible();
  expect(page.url()).toBe(address(ended.actual_stall));
  await tabTo(/^the token$/);
  await page.keyboard.type(TOKEN);
  await page.keyboard.press('Enter');
  await expect(truth(page)).toBeVisible();
  await page.keyboard.press('Home');
  await page.locator('body').evaluate(() => (document.activeElement as HTMLElement).blur());
  await tabTo(/^Overview$/);
  await page.keyboard.press('Enter');
  await page.waitForURL(LIVE);
  expect(await handover.look(page, ended.actual_stall, '/live.html')).toEqual([]);
  expect(lab.refused()).toEqual([]);
  await lab.close();
});

test('all presets from the lab to the vehicle and back: the same kind of address, and nothing else goes over', async ({
  browser,
}) => {
  const addresses: string[] = [];
  const codes: string[] = [];
  for (const [name, recovery] of [
    ['Healthy', false],
    ['A Actual transfer stall', false],
    ['B Stale progress display', false],
    ['C Missing telemetry', false],
    ['C Missing telemetry', true],
  ] as const) {
    const window = await watched(browser);
    const handover = await watchHandover(window.context);
    const page = await window.context.newPage();
    await page.goto(at('/lab.html'));
    await page.getByRole('radio', { name }).check();
    if (recovery) await page.getByRole('checkbox', { name: /with recovery/ }).check();
    await page.getByRole('button', { name: 'Make the session' }).click();
    await page.waitForURL(/\?session=/);
    await page.getByRole('button', { name: 'Start', exact: true }).click();
    const id = new URL(page.url()).searchParams.get('session')!;
    await page.getByRole('link', { name: 'The vehicle as the technician sees it' }).click();
    await page.waitForURL(/live\.html/);
    await expect(page.locator('h1')).toHaveText(/^SYN-[0-9A-Z]{10}$/);
    codes.push((await page.locator('h1').textContent())!);
    expect(await handover.look(page, id)).toEqual([]);
    addresses.push(page.url().replace(id, 'ID'));
    expect(window.refused()).toEqual([]);
    await window.close();
  }
  expect(new Set(addresses)).toEqual(new Set([`${LIVE}?session=ID`]));
  expect(new Set(codes).size).toBe(5);
});
