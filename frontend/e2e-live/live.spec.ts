import fs from 'node:fs';
import path from 'node:path';
import { expect, request, test, type Page } from '@playwright/test';

const LIVE = process.env.LIVE_URL!;
const API = process.env.API_URL!;
const FLAGS = process.env.FLAGS!;
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function cancelAll(): Promise<void> {
  const ctx = await request.newContext({ baseURL: API });
  try {
    for (let attempt = 0; attempt < 20; attempt += 1) {
      const listed = await (await ctx.get(`${API}/sessions?limit=200`)).json();
      const active = (listed.items ?? []).filter(
        (item: { runner_state: string }) => !['FINISHED', 'CANCELLED'].includes(item.runner_state),
      );
      if (active.length === 0) return;
      for (const item of active) {
        await ctx.post(`${API}/sessions/${item.id}/cancel`).catch(() => undefined);
      }
      await sleep(100);
    }
  } finally {
    await ctx.dispose();
  }
}

test.afterEach(cancelAll);

function requests(page: Page): string[] {
  const log: string[] = [];
  page.on('request', (r) => {
    if (r.url().includes('/api/')) log.push(`${r.method()} ${new URL(r.url()).pathname}`);
  });
  return log;
}
const posts = (log: string[]) => log.filter((x) => x.startsWith('POST')).sort();
const runIds = (page: Page) => new URL(page.url()).searchParams.get('run')?.split(',') ?? [];

async function contrastViolations(page: Page): Promise<{ count: number; violations: string[] }> {
  return page.evaluate(() => {
    const rgb = (c: string) => (c.match(/[\d.]+/g) ?? []).slice(0, 3).map(Number);
    const lum = (c: number[]) => {
      const v = c.map((x) => {
        const n = x / 255;
        return n <= 0.03928 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2];
    };
    const background = (el: Element | null): number[] => {
      let bg = [13, 18, 20];
      while (el !== null) {
        const c = getComputedStyle(el).backgroundColor;
        const a = c.startsWith('rgba') ? Number((c.match(/[\d.]+/g) ?? [])[3] ?? 1) : 1;
        if (a > 0) {
          bg = rgb(c);
          break;
        }
        el = el.parentElement;
      }
      return bg;
    };
    const out: string[] = [];
    const parents: HTMLElement[] = [];
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let node = walker.nextNode();
    while (node !== null) {
      if ((node.textContent ?? '').trim().length > 0) {
        const el = node.parentElement;
        if (el !== null && !['SCRIPT', 'STYLE', 'NOSCRIPT'].includes(el.tagName)) parents.push(el);
      }
      node = walker.nextNode();
    }
    let count = 0;
    for (const el of parents) {
      if (el.offsetParent === null) continue;
      if (el.closest('button:disabled, [aria-disabled="true"]') !== null) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) continue;
      const style = getComputedStyle(el);
      const bg = background(el);
      let opacity = 1;
      let p: Element | null = el;
      while (p !== null) {
        opacity *= Number(getComputedStyle(p).opacity);
        p = p.parentElement;
      }
      const fg = rgb(style.color).map((x, i) => x * opacity + bg[i] * (1 - opacity));
      const a = lum(fg);
      const b = lum(bg);
      const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      count += 1;
      if (ratio < 4.5)
        out.push(
          `${el.tagName}.${el.className} ${ratio.toFixed(2)} ${(el.textContent ?? '').trim().slice(0, 30)}`,
        );
    }
    return { count, violations: out };
  });
}

async function openLive(page: Page, url = LIVE): Promise<void> {
  await page.goto(url);
}

async function startRun(page: Page): Promise<string[]> {
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await page.waitForURL(/\?run=/);
  await page.waitForSelector('text=What does the owner see?');
  return runIds(page);
}

async function rows(page: Page): Promise<Record<string, Record<string, string>>> {
  return page.evaluate(() => {
    const out: Record<string, Record<string, string>> = {};
    for (const cell of document.querySelectorAll<HTMLElement>('td[data-row]')) {
      const code = cell.dataset.vehicle!;
      out[code] ??= {};
      out[code][cell.dataset.row!] = (cell.innerText ?? '').replace(/\s+/g, ' ').trim();
    }
    return out;
  });
}

async function headTimes(page: Page): Promise<Record<string, number>> {
  return page.evaluate(() => {
    const out: Record<string, number> = {};
    const shared = document.querySelector('.dock-state small')?.textContent ?? '';
    const sharedAt = shared.match(/^t = ([\d,]+) s/);
    for (const th of document.querySelectorAll<HTMLElement>('th.vehicle-head')) {
      const text = th.querySelector('.vehicle-time')?.textContent ?? shared;
      const at = text.match(/t = ([\d,]+) s/);
      out[th.dataset.vehicle!] = at
        ? Number(at[1].replace(/,/g, ''))
        : sharedAt
          ? Number(sharedAt[1].replace(/,/g, ''))
          : -1;
    }
    return out;
  });
}

test('way of a person: create, stop at 600, values, play, three ends', async ({ browser }) => {
  const page = await browser.newPage();
  const log = requests(page);
  await openLive(page);
  await expect(page.getByRole('button', { name: 'Compare 50% Conditions' })).toBeVisible();
  expect(log).toEqual([]);
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).dblclick();
  await page.waitForURL(/\?run=/);
  await page.waitForSelector('text=What does the owner see?');
  expect(posts(log).filter((x) => x.includes('/comparisons/50'))).toHaveLength(1);
  await page.getByRole('button', { name: '120x' }).click();
  await expect(page.locator('.dock-state b')).toHaveText('Paused', { timeout: 20_000 });
  await expect(page.getByText('All three owners last saw 50 %')).toBeVisible();
  const atStop = await rows(page);
  expect(Object.keys(atStop)).toHaveLength(3);
  const tuple = Object.values(atStop).map((r) => `${r.owner}|${r.received}|${r.moving}|${r.age}`);
  expect(tuple).toHaveLength(3);
  expect(
    tuple.some(
      (x) =>
        x.startsWith('Unknown now was 50 %') &&
        x.includes('Unknown now was 50 %, 500 MB') &&
        x.includes('Unknown now was 10 Mbps') &&
        x.includes('200 s'),
    ),
  ).toBe(true);
  expect(
    tuple.some(
      (x) =>
        x.startsWith('50 %|') &&
        x.includes('500 of 1,000 MB') &&
        /(?:^|\D)0 Mbps/.test(x) &&
        x.includes('0 s Received at t = 600 s'),
    ),
  ).toBe(true);
  expect(
    tuple.some(
      (x) =>
        x.startsWith('50 %|') &&
        x.includes('750 of 1,000 MB') &&
        x.includes('10 Mbps') &&
        x.includes('0 s Received at t = 600 s'),
    ),
  ).toBe(true);
  const stopPosts = posts(log).length;
  await page.reload();
  await page.waitForSelector('text=What does the owner see?');
  expect(await runIds(page)).toHaveLength(3);
  expect(Object.keys(await rows(page))).toHaveLength(3);
  expect(posts(log).slice(stopPosts)).toEqual([]);
  await page.getByRole('button', { name: 'Play' }).click();
  await expect(page.getByText('One failed, one completed and one unconfirmed')).toBeVisible({
    timeout: 30_000,
  });
  await expect(page.locator('.link-state')).toHaveText('Ended');
  const endPosts = posts(log).length;
  await page.reload();
  await page.waitForSelector('text=What does the owner see?');
  expect(await runIds(page)).toHaveLength(3);
  expect(Object.keys(await rows(page))).toHaveLength(3);
  expect(posts(log).slice(endPosts)).toEqual([]);
  await page.close();
});

test('address: reload, second window, back/forward and slow starts', async ({ browser }) => {
  const page = await browser.newPage();
  const log = requests(page);
  await openLive(page);
  const first = await startRun(page);
  await page.getByRole('button', { name: 'Pause' }).click();
  await expect(page.locator('.command-results')).toContainText('Pause:');
  const before = log.length;
  await page.reload();
  await page.waitForSelector('text=What does the owner see?');
  expect(posts(log.slice(before))).toEqual([]);
  expect(runIds(page)).toEqual(first);
  const other = await browser.newPage();
  await openLive(other, page.url());
  await other.waitForSelector('text=What does the owner see?');
  expect(await runIds(other)).toEqual(first);
  await other.close();
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await page.waitForFunction(
    (old) => new URL(location.href).searchParams.get('run') !== old,
    first.join(','),
  );
  const second = runIds(page);
  expect(second).not.toEqual(first);
  await page.waitForSelector('text=What does the owner see?');
  await expect(page.locator('.command-results')).not.toContainText('Pause:');
  await page.goBack();
  await page.waitForSelector('text=What does the owner see?');
  expect(runIds(page)).toEqual(first);
  await page.goForward();
  await page.waitForSelector('text=What does the owner see?');
  expect(runIds(page)).toEqual(second);
  // slow starts: address exists before the three starts finish; reload keeps the run
  await page.route('**/start', async (route) => {
    await sleep(1400);
    await route.continue();
  });
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await page.waitForFunction(
    (old) => new URL(location.href).searchParams.get('run') !== old,
    second.join(','),
  );
  const slow = runIds(page);
  expect(slow).toHaveLength(3);
  const postsBefore = posts(log).filter((x) => x.includes('/comparisons/50')).length;
  await page.reload();
  await page.waitForSelector('text=Download not started');
  expect(runIds(page)).toEqual(slow);
  expect(posts(log).filter((x) => x.includes('/comparisons/50')).length).toBe(postsBefore);
  await page.unroute('**/start');
  await page.close();
});

test('killed backend: reconnect at the table, paused by restart, play goes on to the end', async ({
  browser,
}) => {
  const page = await browser.newPage();
  await openLive(page);
  await startRun(page);
  await page.getByRole('button', { name: '120x' }).click();
  await sleep(700);
  const before = await headTimes(page);
  fs.writeFileSync(path.join(FLAGS, 'kill'), '');
  const started = Date.now();
  while (!fs.existsSync(path.join(FLAGS, 'down'))) await sleep(40);
  await expect(page.locator('.link-state')).toContainText('Reconnecting', { timeout: 3000 });
  await expect(page.locator('[data-not-current="true"]')).toHaveCount(1);
  await expect(page.locator('.not-current-note')).toContainText('values are not current');
  const contrast = await contrastViolations(page);
  expect(contrast.count).toBeGreaterThanOrEqual(150);
  expect(contrast.violations).toEqual([]);
  expect(Date.now() - started).toBeLessThan(6000);
  fs.writeFileSync(path.join(FLAGS, 'up'), '');
  while (!fs.existsSync(path.join(FLAGS, 'ready'))) await sleep(40);
  await expect(page.locator('.link-state')).toContainText('Paused by a backend restart', {
    timeout: 20000,
  });
  const paused = await headTimes(page);
  for (const code of Object.keys(before)) {
    expect(paused[code]).toBeGreaterThanOrEqual(before[code]);
  }
  await page.getByRole('button', { name: 'Play' }).click();
  await expect(page.locator('.dock-state small')).toContainText('t = 600 s', { timeout: 30000 });
  const atBarrier = await headTimes(page);
  for (const code of Object.keys(before)) {
    expect(atBarrier[code]).toBeGreaterThanOrEqual(before[code]);
    expect(atBarrier[code]).toBe(600);
  }
  await expect(page.locator('.dock-state b')).toHaveText('Paused');
  await page.getByRole('button', { name: 'Play' }).click();
  await expect(page.getByText('One failed, one completed and one unconfirmed')).toBeVisible({
    timeout: 30000,
  });
  expect(await page.locator('.link-state').innerText()).toBe('Ended');
  await page.close();
});

test('commands: pause, play, speed, one 503 then Repeat, one start refused then started alone', async ({
  browser,
}) => {
  const page = await browser.newPage();
  await openLive(page);
  await startRun(page);
  await page.getByRole('button', { name: 'Pause' }).click();
  await expect(page.locator('.command-results')).toContainText('Pause:');
  await page.getByRole('button', { name: 'Play' }).click();
  await expect(page.locator('.command-results')).toContainText('Play:');
  let failed = false;
  await page.route('**/speed', async (route) => {
    if (!failed) {
      failed = true;
      await route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: '{"message":"busy"}',
      });
    } else await route.continue();
  });
  await page.getByRole('button', { name: '120x' }).click();
  await expect(page.locator('.command-results')).toContainText('not confirmed');
  await page.locator('.command-results').getByRole('button', { name: 'Repeat' }).click();
  await expect(page.locator('.command-results')).not.toContainText('not confirmed');
  await page.unroute('**/speed');
  await page.close();
  // a refused start: the run is shown, the refused vehicle can be started alone
  const p2 = await browser.newPage();
  let refused = false;
  const startCalls: string[] = [];
  await p2.route('**/start', async (route) => {
    startCalls.push(route.request().url());
    if (!refused) {
      refused = true;
      await route.fulfill({
        status: 429,
        contentType: 'application/json',
        body: '{"message":"Limit reached."}',
      });
    } else await route.continue();
  });
  await openLive(p2);
  await p2.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await p2.waitForURL(/\?run=/);
  await expect(p2.locator('.command-results')).toContainText('Start:');
  await expect(p2.locator('.command-results')).toContainText('Limit reached.');
  await p2.locator('.command-results').getByRole('button', { name: 'Start this vehicle' }).click();
  await expect(p2.locator('.command-results')).toContainText('Start:');
  await expect(p2.locator('.command-results li')).toHaveCount(1);
  await expect(p2.locator('.command-results')).not.toContainText('Limit reached. Repe');
  expect(startCalls.length).toBeGreaterThanOrEqual(4);
  await p2.unroute('**/start');
  await p2.close();
});

test('looks, contrast, keyboard and nothing forbidden on the page or in requests', async ({
  browser,
}) => {
  let textCount = 0;
  for (const [width, height] of [
    [1440, 900],
    [390, 844],
  ]) {
    const page = await browser.newPage({ viewport: { width, height } });
    const log = requests(page);
    const consoleErrors: string[] = [];
    page.on('console', (m) => {
      if (m.type() === 'error') consoleErrors.push(m.text());
    });
    await openLive(page);
    await startRun(page);
    const size = await page.evaluate(() => ({
      sw: document.documentElement.scrollWidth,
      cw: document.documentElement.clientWidth,
    }));
    expect(size.sw).toBeLessThanOrEqual(size.cw);
    const contrast = await contrastViolations(page);
    textCount += contrast.count;
    expect(contrast.violations).toEqual([]);
    expect(consoleErrors).toEqual([]);
    for (const h of await page.locator('th.vehicle-head').all()) await expect(h).toBeVisible();
    expect(await page.locator('th.vehicle-head').count()).toBe(3);
    const outside = await page.evaluate(() => {
      const heads = Object.fromEntries(
        [...document.querySelectorAll<HTMLElement>('th.vehicle-head')].map((h) => [
          h.dataset.vehicle!,
          h.getBoundingClientRect(),
        ]),
      );
      const bad: string[] = [];
      for (const td of document.querySelectorAll<HTMLElement>('td[data-row]')) {
        const head = heads[td.dataset.vehicle!];
        const r = td.getBoundingClientRect();
        if (!head || r.left < head.left - 2 || r.right > head.right + 2)
          bad.push(`cell ${td.dataset.vehicle} ${td.dataset.row}`);
        for (const child of td.querySelectorAll<HTMLElement>('*')) {
          const c = child.getBoundingClientRect();
          if (c.width > 0 && (c.left < r.left - 2 || c.right > r.right + 2))
            bad.push(`${child.tagName} ${td.dataset.row}`);
        }
      }
      return bad.slice(0, 10);
    });
    expect(outside).toEqual([]);
    const text = await page.locator('body').innerText();
    expect(text).not.toMatch(
      /healthy|actual_stall|stale_display|missing_telemetry|ground.?truth|\/lab/i,
    );
    expect(text).not.toMatch(/(?<!NOT )\b(FAILED|COMPLETED|UNCONFIRMED)\b/);
    expect(log.join('\n')).not.toMatch(
      /scenario|healthy|stall|display|silence|\/lab|ground|evaluator/i,
    );
    // keyboard: Tab reaches a visible focus outline
    await page.keyboard.press('Tab');
    const focus = await page.evaluate(() => {
      const e = document.activeElement as HTMLElement | null;
      if (!e) return null;
      const s = getComputedStyle(e);
      return { tag: e.tagName, outline: s.outlineStyle, width: s.outlineWidth };
    });
    expect(focus).not.toBeNull();
    expect(focus!.outline === 'none' && focus!.width === '0px').toBe(false);
    if (width === 390) {
      await page.close();
    } else {
      // order of the columns is the order of the server
      const ids = runIds(page);
      const codes: string[] = [];
      for (const id of ids) {
        codes.push(
          (await (await page.request.get(`${API}/sessions/${id}/diagnostics`)).json()).session
            .synthetic_code,
        );
      }
      expect(
        await page
          .locator('th.vehicle-head')
          .evaluateAll((els) => els.map((e) => (e as HTMLElement).dataset.vehicle)),
      ).toEqual(codes);
      await page.close();
      await cancelAll();
    }
  }
  expect(textCount).toBeGreaterThanOrEqual(150);
});

async function tabTo(page: Page, name: string): Promise<void> {
  for (let i = 0; i < 100; i += 1) {
    await page.keyboard.press('Tab');
    const active = await page.evaluate(() => (document.activeElement?.textContent ?? '').trim());
    if (active === name) return;
  }
  throw new Error(`Tab never reached ${name}`);
}

test('the whole way is usable by keyboard alone', async ({ browser }) => {
  const page = await browser.newPage();
  await openLive(page);
  await tabTo(page, 'Compare 50% Conditions');
  await page.keyboard.press('Enter');
  await page.waitForURL(/\?run=/);
  await page.waitForSelector('text=What does the owner see?');
  await tabTo(page, 'Pause');
  await page.keyboard.press('Enter');
  await expect(page.locator('.command-results')).toContainText('Pause:');
  await tabTo(page, 'Play');
  await page.keyboard.press('Enter');
  await expect(page.locator('.command-results')).toContainText('Play:');
  await tabTo(page, '120x');
  await page.keyboard.press('Enter');
  await expect(page.locator('.command-results')).toContainText('Speed 120x:');
  await page.close();
});

test('a refused new run keeps the open run usable, can be closed, and is not retried', async ({
  browser,
}) => {
  const page = await browser.newPage();
  const log = requests(page);
  let creations = 0;
  await page.route('**/comparisons/50', async (route) => {
    creations += 1;
    if (creations === 1) await route.continue();
    else if (creations === 2)
      await route.fulfill({
        status: 429,
        contentType: 'application/json',
        body: '{"message":"Limit reached."}',
      });
    else
      await route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: '{"message":"busy"}',
      });
  });
  await openLive(page);
  const ids = await startRun(page);
  await page.getByRole('button', { name: 'Pause' }).click();
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await expect(page.locator('.banner-notice')).toContainText('No new run was created.');
  await expect(page.locator('.banner-notice')).toContainText('Limit reached.');
  await expect(page.locator('.banner-notice')).not.toContainText('Trying again');
  expect(runIds(page)).toEqual(ids);
  await expect(page.getByRole('button', { name: 'Pause' })).toBeDisabled();
  await page.getByRole('button', { name: '120x' }).click();
  await expect(page.locator('.command-results')).toContainText('Speed 120x:');
  await expect(page.locator('.banner-notice')).toHaveCount(0);
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await expect(page.locator('.banner-notice')).toContainText('busy');
  const at = posts(log).filter((x) => x.includes('/comparisons/50')).length;
  await sleep(3000);
  expect(posts(log).filter((x) => x.includes('/comparisons/50')).length).toBe(at);
  expect(runIds(page)).toEqual(ids);
  await page.locator('.banner-notice').getByRole('button', { name: 'Close' }).click();
  await expect(page.locator('.banner-notice')).toHaveCount(0);
  expect(runIds(page)).toEqual(ids);
  await page.close();
});

test('a refusal while the open run pauses keeps the paused state', async ({ browser }) => {
  const page = await browser.newPage();
  let release: () => void = () => undefined;
  let n = 0;
  await page.route('**/comparisons/50', async (route) => {
    if (n++ === 0) return route.continue();
    await new Promise<void>((resolve) => {
      release = resolve;
    });
    await route.fulfill({
      status: 429,
      contentType: 'application/json',
      body: '{"message":"Limit reached."}',
    });
  });
  await openLive(page);
  const ids = await startRun(page);
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await page.getByRole('button', { name: 'Pause' }).click();
  await expect(page.locator('.dock-state b')).toHaveText('Paused');
  release();
  await expect(page.locator('.banner-notice')).toContainText('Limit reached.');
  await expect(page.locator('.dock-state b')).toHaveText('Paused');
  await expect(page.getByRole('button', { name: 'Play' })).toBeEnabled();
  expect(runIds(page)).toEqual(ids);
  await page.close();
});

test('the first creation is tried again with the same key when the connection breaks', async ({
  browser,
}) => {
  const page = await browser.newPage();
  const keys: string[] = [];
  await page.route('**/comparisons/50', async (route) => {
    keys.push(route.request().headers()['idempotency-key'] ?? '');
    if (keys.length === 1) await route.abort('connectionreset');
    else await route.continue();
  });
  await openLive(page);
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await page.waitForURL(/\?run=/, { timeout: 15000 });
  await page.waitForSelector('text=What does the owner see?');
  expect(keys.length).toBe(2);
  expect(keys[0]).toBe(keys[1]);
  expect(runIds(page)).toHaveLength(3);
  await page.close();
});

test('a new run is tried again after the backend was away, and its ids reach the address', async ({
  browser,
}) => {
  for (const f of ['kill', 'up', 'down', 'ready']) fs.rmSync(path.join(FLAGS, f), { force: true });
  const page = await browser.newPage();
  await openLive(page);
  fs.writeFileSync(path.join(FLAGS, 'kill'), '');
  while (!fs.existsSync(path.join(FLAGS, 'down'))) await sleep(40);
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await expect(page.getByText('Trying again')).toBeVisible({ timeout: 5000 });
  fs.writeFileSync(path.join(FLAGS, 'up'), '');
  while (!fs.existsSync(path.join(FLAGS, 'ready'))) await sleep(40);
  await page.waitForURL(/\?run=/, { timeout: 20000 });
  await page.waitForSelector('text=What does the owner see?');
  expect(runIds(page)).toHaveLength(3);
  await expect(page.locator('th.vehicle-head')).toHaveCount(3);
  await page.close();
});

test('without a table, a refused new run shows its reason', async ({ browser }) => {
  const page = await browser.newPage();
  await openLive(
    page,
    `${LIVE}?run=11111111-1111-4111-8111-111111111111,22222222-2222-4222-8222-222222222222,33333333-3333-4333-8333-333333333333`,
  );
  await expect(page.getByText('This run does not exist on this backend.')).toBeVisible();
  await page.route('**/comparisons/50', (route) =>
    route.fulfill({
      status: 429,
      contentType: 'application/json',
      body: '{"message":"Limit reached."}',
    }),
  );
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await expect(page.getByText('Limit reached.')).toBeVisible();
  await expect(page.locator('h1')).toContainText('could not be loaded');
  await page.close();
});

test('Play starts and lists only a vehicle that has not begun', async ({ browser }) => {
  const page = await browser.newPage();
  let n = 0;
  await page.route('**/start', async (route) => {
    if (n++ === 0)
      await route.fulfill({
        status: 429,
        contentType: 'application/json',
        body: '{"message":"Limit reached."}',
      });
    else await route.continue();
  });
  await openLive(page);
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await page.waitForURL(/\?run=/);
  await expect(page.locator('.command-results')).toContainText('Limit reached.');
  await page.getByRole('button', { name: 'Play', exact: true }).click();
  await expect(page.locator('.command-results')).toContainText('Play:');
  await expect(page.locator('.command-results li')).toHaveCount(1);
  await expect(page.locator('.command-results')).not.toContainText('was not asked');
  await page.close();
});

test('old command results go with their run', async ({ browser }) => {
  const page = await browser.newPage();
  await openLive(page);
  const first = await startRun(page);
  await page.getByRole('button', { name: 'Pause' }).click();
  await expect(page.locator('.command-results')).toContainText('Pause:');
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await page.waitForFunction(
    (old) => new URL(location.href).searchParams.get('run') !== old,
    first.join(','),
  );
  await page.waitForSelector('text=What does the owner see?');
  await expect(page.locator('.command-results')).toContainText('Start:');
  await expect(page.locator('.command-results')).not.toContainText(first[0]);
  await page.close();
});

test('Try again on a missing run only reads and sends no POST', async ({ browser }) => {
  const page = await browser.newPage();
  const log = requests(page);
  await openLive(
    page,
    `${LIVE}?run=11111111-1111-4111-8111-111111111111,22222222-2222-4222-8222-222222222222,33333333-3333-4333-8333-333333333333`,
  );
  await expect(page.getByText('This run does not exist on this backend.')).toBeVisible();
  const before = page.url();
  await page.getByRole('button', { name: 'Try again', exact: true }).click();
  await sleep(2500);
  expect(posts(log)).toEqual([]);
  expect(page.url()).toBe(before);
  await page.close();
});

test('start 502, Repeat, Pause, Play: all three go on by state, not by /start', async ({
  browser,
}) => {
  const page = await browser.newPage();
  const log = requests(page);
  let starts = 0;
  await page.route('**/start', async (route) => {
    starts += 1;
    if (starts === 1)
      await route.fulfill({
        status: 502,
        contentType: 'application/json',
        body: '{"message":"Bad gateway"}',
      });
    else await route.continue();
  });
  await openLive(page);
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await page.waitForURL(/\?run=/);
  await expect(page.locator('.command-results')).toContainText('not confirmed');
  await page.locator('.command-results').getByRole('button', { name: 'Repeat' }).click();
  await expect(page.locator('.command-results')).not.toContainText('not confirmed');
  await page.getByRole('button', { name: 'Pause' }).click();
  await expect(page.locator('.command-results')).toContainText('Pause:');
  await page.getByRole('button', { name: '120x' }).click();
  await page.getByRole('button', { name: 'Play' }).click();
  await expect(page.locator('.command-results')).toContainText('Play:');
  await expect(page.locator('.dock-state small')).toContainText('t = 600 s', { timeout: 25_000 });
  await expect(page.locator('.dock-state b')).toHaveText('Paused');
  await page.getByRole('button', { name: 'Play' }).click();
  await expect(page.getByText('One failed, one completed and one unconfirmed')).toBeVisible({
    timeout: 30_000,
  });
  const all = posts(log);
  expect(all.filter((x) => x.endsWith('/start'))).toHaveLength(4);
  expect(all.filter((x) => x.endsWith('/pause'))).toHaveLength(3);
  expect(all.filter((x) => x.endsWith('/resume')).length).toBeGreaterThanOrEqual(3);
  await page.close();
});
