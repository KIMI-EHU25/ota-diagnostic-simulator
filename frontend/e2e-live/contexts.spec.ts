import { expect, test, type Page } from '@playwright/test';
import {
  API,
  LIVE,
  VIRTUAL_TIME,
  cancelAll,
  contrastViolations,
  saveReport,
  sessionsOf,
  startRun,
} from './support/live';
import { watchHandover } from './support/handover';
import { refusal, watched, type Asked } from './support/requests';
import { neutralCode, newSession, vehicleUrl } from './support/vehicle';

/** The technician, the lab and the evaluation are three documents that know nothing of each other. */
const at = (path: string): string => new URL(path, LIVE).href;
const ID = '11111111-1111-4111-8111-111111111111';
const head = (page: Page, name: string) =>
  page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name, exact: true });
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });

test.afterEach(() => cancelAll());

test('three documents with one head; / leads to the technician; opening one commands nothing', async ({
  browser,
}) => {
  for (const width of [1440, 390]) {
    const window = await watched(browser, { viewport: { width, height: 844 } });
    const page = await window.context.newPage();
    const errors: string[] = [];
    page.on('console', (one) => one.type() === 'error' && errors.push(one.text()));
    page.on('pageerror', (one) => errors.push(one.message));
    await page.goto(at('/'));
    expect(page.url()).toBe(LIVE);
    await expect(button(page, 'Compare 50% Conditions')).toBeVisible();
    await expect(head(page, 'Overview')).toHaveAttribute('aria-current', 'page');

    // Inside the document the page stays the same one; the browser's Back works as well.
    await page.evaluate(() => Object.assign(window, { same: true }));
    await head(page, 'History').click();
    expect(page.url()).toBe(`${LIVE}?view=history`);
    await expect(page.getByRole('heading', { level: 1, name: 'History' })).toBeVisible();
    await expect(head(page, 'History')).toHaveAttribute('aria-current', 'page');
    await page.goBack();
    await expect(button(page, 'Compare 50% Conditions')).toBeVisible();
    await page.goForward();
    await head(page, 'Overview').click();
    expect(page.url()).toBe(LIVE);
    expect(await page.evaluate(() => 'same' in window)).toBe(true);

    await head(page, 'Lab').click();
    await expect(page.getByRole('heading', { level: 1, name: 'Lab' })).toBeVisible();
    expect(page.url()).toBe(at('/lab.html'));
    expect(await page.evaluate(() => 'same' in window)).toBe(false);
    for (const name of ['/live.html', '/lab.html', '/evaluation.html']) {
      await page.goto(at(name));
      await expect(page.getByText('Local live simulation, synthetic data')).toBeVisible();
      await expect(page.getByText('It does not monitor a vehicle.')).toBeVisible();
      await expect(head(page, 'Overview')).toBeVisible();
      const wide = await page.evaluate(() => document.documentElement.scrollWidth);
      expect(wide).toBeLessThanOrEqual(width);
      expect((await contrastViolations(page)).violations).toEqual([]);
      // The way to the evaluation stands in the lab only.
      const links = await page.locator('a').evaluateAll((all) => all.map((a) => a.outerHTML));
      if (name !== '/lab.html') expect(links.join()).not.toContain('evaluation.html');
    }
    await head(page, 'Overview').click();
    await expect(button(page, 'Compare 50% Conditions')).toBeVisible();
    expect((await fetch(at('/nothing.html'))).status).toBe(404);
    expect(window.refused()).toEqual([]);
    // Opening a page reads, sends no command, and each document reads only what is its own.
    const read = window.asked().filter(({ url }) => url.includes('/api/'));
    expect(
      new Set(read.map(({ by, method, url }) => `${by} ${method} ${new URL(url).pathname}`)),
    ).toEqual(
      new Set([
        'technician GET /api/v1/overview',
        'technician GET /api/v1/sessions',
        'lab GET /api/v1/scenarios',
        'lab GET /api/v1/sessions',
        'lab GET /api/v1/vehicles',
      ]),
    );
    expect(errors).toEqual([]);
    await window.close();
  }
});

test('leaving while a comparison is being made: its late answer does not take the page back', async ({
  browser,
}) => {
  const page = await browser.newPage();
  const sent: string[] = [];
  page.on('request', (one) => {
    if (one.method() !== 'GET') sent.push(new URL(one.url()).pathname);
  });
  for (const [name, search] of [
    ['History', '?view=history'],
    ['Overview', ''],
  ]) {
    let release = (): void => undefined;
    const held = new Promise<void>((done) => (release = done));
    await page.route('**/comparisons/50', async (route) => {
      await held;
      await route.continue().catch(() => undefined);
    });
    await page.goto(LIVE);
    await button(page, 'Compare 50% Conditions').click();
    await expect.poll(() => sent.length).toBe(1);
    await head(page, name).click();
    release();
    await page.waitForTimeout(1_000);
    expect(new URL(page.url()).search).toBe(search);
    await expect(head(page, name)).toHaveAttribute('aria-current', 'page');
    // Nothing is started behind the back of the person, and the next press works.
    expect(sent.splice(0)).toEqual(['/api/v1/comparisons/50']);
    await page.unroute('**/comparisons/50');
  }
  await startRun(page);
  await expect(page.locator('th.vehicle-head')).toHaveCount(3);
  await page.close();
});

test('the list of requests: each context has its own, and nothing else is allowed', () => {
  const asks = (by: Asked['by'], line: string, comparison: string[] = []) => {
    const [method, path] = line.split(' ');
    const url = path.startsWith('/') ? at(path.replace(/^\/~/, '/api/v1')) : path;
    return refusal({ method, url, by }, new Set(comparison)) === null;
  };
  const allowed: [Asked['by'], string, string[]?][] = [
    ['technician', 'GET /~/overview'],
    ['technician', `GET /~/sessions/${ID}/stream?numbering=public-1&after=0`],
    ['technician', `POST /~/sessions/${ID}/start`, [ID]],
    ['lab', 'GET /~/scenarios'],
    ['lab', `POST /~/sessions/${ID}/cancel`],
    ['evaluation', `GET /~/sessions/${ID}/ground-truth`],
    ['evaluation', `GET /~/sessions/${ID}/report?format=json`],
    ['lab', `GET /live.html?session=${ID}`],
  ];
  const refused: [Asked['by'], string, string[]?][] = [
    ['technician', 'GET /~/scenarios'],
    ['technician', `GET /~/sessions/${ID}/ground-truth`],
    ['technician', `GET /~/sessions/${ID}`],
    ['technician', 'POST /~/sessions'],
    ['technician', `POST /~/sessions/${ID}/start`],
    ['technician', `POST /~/sessions/${ID}/cancel`, [ID]],
    ['technician', 'GET /~/sessions?scenario=1'],
    ['lab', `GET /~/sessions/${ID}/ground-truth`],
    ['lab', `GET /~/sessions/${ID}/diagnostics`],
    ['lab', `GET /~/sessions/${ID}/events`],
    ['lab', 'POST /~/comparisons/50'],
    ['evaluation', `GET /~/sessions/${ID}/report?format=html`],
    ['evaluation', `GET /~/sessions/${ID}/report`],
    ['evaluation', `POST /~/sessions/${ID}/pause`],
    ['evaluation', 'GET /~/sessions'],
    [null, `GET /~/sessions/${ID}`],
    ['technician', `GET /live.html?session=${ID}&preset=A`],
    ['technician', 'GET /live.html?view=lab'],
    ['technician', 'GET http://example.invalid/'],
  ];
  expect(allowed.filter(([by, line, run]) => !asks(by, line, run))).toEqual([]);
  expect(refused.filter(([by, line, run]) => asks(by, line, run))).toEqual([]);
});

test('no way to ask the server passes the record: each one is seen and refused', async ({
  browser,
}) => {
  const window = await watched(browser);
  const page = await window.context.newPage();
  await page.goto(LIVE);
  const ways = await page.evaluate(async () => {
    const to = (way: string) => `${location.origin}/api/v1/scenarios?way=${way}`;
    const script = (way: string) =>
      URL.createObjectURL(new Blob([`fetch('${to(way)}')`], { type: 'text/javascript' }));
    const add = (tag: string, set: Record<string, string>) =>
      document.body.append(Object.assign(document.createElement(tag), set));
    void fetch(to('fetch'));
    const old = new XMLHttpRequest();
    old.open('GET', to('xhr'));
    old.send();
    new EventSource(to('stream'));
    navigator.sendBeacon(to('beacon'));
    new Worker(script('worker'));
    new SharedWorker(script('shared-worker'));
    add('img', { src: to('image') });
    add('iframe', { src: to('frame') });
    add('link', { rel: 'prefetch', href: to('prefetch') });
    Object.assign(document.createElement('a'), { href: to('download'), download: 'x' }).click();
    window.open(to('window'));
    void fetch('http://example.invalid/?way=other-host').catch(() => undefined);
    void fetch('https://example.invalid/?way=encrypted').catch(() => undefined);
    return 'fetch xhr stream beacon worker shared-worker image frame prefetch download window other-host'.split(
      ' ',
    );
  });
  const seen = () => window.refused().join('\n');
  for (const way of ways) await expect.poll(seen, { message: way }).toContain(`way=${way}`);
  await expect.poll(seen).toContain('https://example.invalid');
  await window.close();
});

test('a blind session, walked through completely: nothing is asked that is not in the list', async ({
  browser,
}) => {
  const id = await newSession('missing_telemetry', 'instant', undefined, neutralCode());
  await expect
    .poll(async () => (await sessionsOf([id]))[0].runner_state, { timeout: VIRTUAL_TIME })
    .toBe('FINISHED');
  const window = await watched(browser, { acceptDownloads: true });
  const handover = await watchHandover(window.context);
  const page = await window.context.newPage();
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.link-state')).toHaveText('Ended');
  for (const toggle of await page.locator('.finding-toggle').all()) await toggle.click();
  await page.getByText('The same as a table').click();
  expect(await handover.look(page, id)).toEqual([]);
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await page.getByRole('link', { name: 'To the overview' }).click();

  // From the overview and from the history to the same session, and its report from the list.
  await page.getByRole('link', { name: id, exact: true }).click();
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await head(page, 'History').click();
  const row = page.locator(`tr[data-session="${id}"]`);
  for (const format of ['HTML', 'JSON']) {
    const saved = page.waitForEvent('download');
    await row.getByRole('button', { name: format }).click();
    await (await saved).path();
  }
  await row.getByRole('link').click();
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await head(page, 'Overview').click();

  const ids = await startRun(page);
  await button(page, '120x').click();
  await expect(page.locator('.dock-state b')).toHaveText('Paused', { timeout: VIRTUAL_TIME });
  const code = (await page.locator('th.vehicle-head').first().getAttribute('data-vehicle'))!;
  await saveReport(page, code, 'HTML');
  await saveReport(page, code, 'JSON');
  await page.getByRole('link', { name: 'In detail' }).first().click();
  await expect(page.locator('h1')).toHaveText(code);
  await page.getByRole('link', { name: 'Back to the comparison' }).click();
  await button(page, 'Play').click();
  await button(page, 'Pause').click();
  await button(page, 'Play').click();
  await expect(page.locator('.link-state')).toHaveText('Ended', { timeout: VIRTUAL_TIME });
  await page.reload();
  await expect(page.locator('th.vehicle-head')).toHaveCount(3);

  const asked = window.asked();
  const paths = [...new Set(asked.map(({ method, url }) => `${method} ${new URL(url).pathname}`))];
  for (const path of [
    'POST /api/v1/comparisons/50',
    `GET /api/v1/sessions/${id}/events`,
    `GET /api/v1/sessions/${ids[0]}/stream`,
    `PATCH /api/v1/sessions/${ids[0]}/speed`,
    `POST /api/v1/sessions/${ids[0]}/pause`,
    `POST /api/v1/sessions/${ids[0]}/resume`,
  ])
    expect(paths).toContain(path);
  expect(asked.some(({ url }) => url.endsWith('/report?format=html'))).toBe(true);
  expect(window.refused()).toEqual([]);
  // Nobody commands the blind session: it does not belong to a comparison.
  expect(asked.filter(({ method, url }) => method !== 'GET' && url.includes(id))).toEqual([]);
  await window.close();
});

test.describe('from the lab to the technician goes the ID and nothing else', () => {
  let id = '';
  test.beforeAll(async () => {
    id = await newSession('actual_stall', 'instant', undefined, neutralCode());
  });

  /** From the lab to the session by an ordinary link, as the lab will have it. */
  async function goOver(page: Page, more = '', policy = ''): Promise<void> {
    await page.evaluate(
      ([to, referrerPolicy]) => {
        const link = Object.assign(document.createElement('a'), { href: to, textContent: 'Go' });
        if (referrerPolicy !== '') link.referrerPolicy = referrerPolicy;
        document.body.append(link);
      },
      [`live.html?session=${id}${more}`, policy],
    );
    await page.getByRole('link', { name: 'Go', exact: true }).click();
    await page.waitForURL(/live\.html/);
    await page.waitForLoadState();
  }

  test('an ordinary link leaves nothing behind', async ({ browser }) => {
    const context = await browser.newContext();
    const handover = await watchHandover(context);
    const page = await context.newPage();
    await page.goto(at(`/lab.html?session=${id}`));
    await goOver(page);
    await expect(page.locator('h1')).toHaveText(/^SYN-[0-9A-Z]{10}$/);
    expect(await handover.look(page, id)).toEqual([]);
    await context.close();
  });

  /** One hint in each way that the browser has, and the name under which it must be found. */
  const HINTS: [way: string, plant: (page: Page) => Promise<unknown>][] = [
    ['address', (page) => goOver(page, '&preset=A')],
    ['address', (page) => goOver(page, '#A')],
    ['referrer', (page) => goOver(page, '', 'unsafe-url')],
    ['window.name', (page) => page.evaluate(() => (window.name = 'A'))],
    ['localStorage', (page) => page.evaluate(() => localStorage.setItem('x', 'A'))],
    ['sessionStorage', (page) => page.evaluate(() => sessionStorage.setItem('x', 'A'))],
    [
      'storage written',
      (page) =>
        page.evaluate(() => {
          localStorage.setItem('x', 'A');
          localStorage.removeItem('x');
        }),
    ],
    ['cookie', (page) => page.evaluate(() => (document.cookie = 'x=A'))],
    [
      'IndexedDB',
      (page) =>
        page.evaluate(
          () =>
            new Promise((done) => {
              indexedDB.open('A').onsuccess = () => done(null);
            }),
        ),
    ],
    ['caches', (page) => page.evaluate(async () => void (await caches.open('A')))],
    [
      'files',
      (page) =>
        page.evaluate(async () => {
          const directory = await navigator.storage.getDirectory();
          await directory.getFileHandle('A', { create: true });
        }),
    ],
    [
      'service worker',
      (page) =>
        page.evaluate(() => navigator.serviceWorker.register('/A.js').catch(() => undefined)),
    ],
    [
      'shared worker',
      (page) => page.evaluate(() => void new SharedWorker('data:text/javascript,', 'A')),
    ],
    [
      'broadcast',
      (page) => page.evaluate(() => new BroadcastChannel('x').postMessage({ preset: 'A' })),
    ],
    [
      'back: title',
      (page) =>
        page.route('**/lab.html', async (route) => {
          const body = await (await route.fetch()).text();
          await route.fulfill({
            contentType: 'text/html',
            body: body.replace(/<title>.*<\/title>/, '<title>Preset A</title>'),
          });
        }),
    ],
    [
      'back: history.state',
      (page) => page.evaluate(() => history.replaceState({ preset: 'A' }, '')),
    ],
    ['history', (page) => page.evaluate(() => history.replaceState(null, '', '?preset=A'))],
    ['back', (page) => page.evaluate(() => history.replaceState(null, '', '?preset=A'))],
    [
      'back: navigation state',
      (page) =>
        page.evaluate(() => {
          const { navigation } = window as unknown as {
            navigation: { updateCurrentEntry(how: object): void };
          };
          navigation.updateCurrentEntry({ state: { preset: 'A' } });
        }),
    ],
  ];
  for (const [index, [way, plant]] of HINTS.entries())
    test(`a hint is found, ${index + 1}: ${way}`, async ({ browser }) => {
      const context = await browser.newContext();
      const handover = await watchHandover(context);
      const page = await context.newPage();
      await page.goto(at('/lab.html'));
      await plant(page);
      if (page.url().includes('lab.html')) await goOver(page);
      const found = await handover.look(page, id);
      expect(found.map((one) => one.slice(0, one.lastIndexOf(': ')))).toContain(way);
      await context.close();
    });

  test('a hint is found between two windows: opener, message, storage event, locks', async ({
    browser,
  }) => {
    const context = await browser.newContext();
    const handover = await watchHandover(context);
    const lab = await context.newPage();
    await lab.goto(at('/lab.html'));
    const [page] = await Promise.all([
      context.waitForEvent('page'),
      lab.evaluate((to) => {
        Object.assign(window, { other: window.open(to) });
        void navigator.locks.request('A', () => new Promise(() => undefined));
      }, `live.html?session=${id}`),
    ]);
    await page.waitForLoadState();
    await lab.evaluate(() => {
      (window as unknown as { other: Window }).other.postMessage('A', '*');
      localStorage.setItem('x', 'A');
    });
    await expect
      .poll(async () => (await handover.look(page, id)).join('\n'))
      .toMatch(/^message: "A"$[^]*^storage event: "A"$/m);
    const found = (await handover.look(page, id)).join('\n');
    expect(found).toMatch(/^opener: /m);
    expect(found).toMatch(/^locks: \["A"\]$/m);
    await context.close();
  });

  test('a vehicle code that says something is found, and so is another session', async ({
    browser,
  }) => {
    const telling = await newSession('actual_stall', 'instant', undefined, 'SYN-STALL-01');
    const context = await browser.newContext();
    const handover = await watchHandover(context);
    const page = await context.newPage();
    await page.goto(at(`/lab.html?session=${id}`));
    await page.goto(vehicleUrl(telling));
    const found = (await handover.look(page, telling)).join('\n');
    expect(found).toContain('vehicle code: SYN-STALL-01');
    expect(found).toContain(`back: ${at(`/lab.html?session=${id}`)}`);
    expect(await (await fetch(`${API}/sessions/${id}`)).json()).toBeTruthy();
    await context.close();
  });
});
