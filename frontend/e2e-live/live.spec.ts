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

async function contrastViolations(page: Page): Promise<string[]> {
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
    const nodes = document.querySelectorAll<HTMLElement>(
      'main h1, main h2, main .link-state, main .not-current-note, main td .val, main .vehicle-head b, main .command-results li, main .dock-state b, main .dock-state small',
    );
    for (const el of nodes) {
      if (el.offsetParent === null) continue;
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
      if (ratio < 4.5) out.push(`${el.tagName}.${el.className} ${ratio.toFixed(2)}`);
    }
    return out;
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
  const owners = Object.values(atStop).map((r) => r.owner);
  expect(owners.filter((x) => x.startsWith('50 %'))).toHaveLength(2);
  expect(owners.filter((x) => x.startsWith('Unknown now'))).toHaveLength(1);
  expect(Object.values(atStop).some((r) => r.received.includes('750 of 1,000 MB'))).toBe(true);
  expect(Object.values(atStop).some((r) => r.received.includes('500 of 1,000 MB'))).toBe(true);
  expect(Object.values(atStop).some((r) => r.received.startsWith('Unknown now'))).toBe(true);
  expect(Object.values(atStop).some((r) => r.moving.includes('0 Mbps'))).toBe(true);
  expect(
    Object.values(atStop).some(
      (r) => r.moving.includes('10 Mbps') && !r.moving.startsWith('Unknown'),
    ),
  ).toBe(true);
  expect(Object.values(atStop).some((r) => r.age.includes('200 s'))).toBe(true);
  await page.getByRole('button', { name: 'Play' }).click();
  await expect(page.getByText('One failed, one completed and one unconfirmed')).toBeVisible({
    timeout: 30_000,
  });
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await page.close();
});

test('address: reload, second window, back/forward and slow starts', async ({ browser }) => {
  const page = await browser.newPage();
  const log = requests(page);
  await openLive(page);
  const first = await startRun(page);
  await page.getByRole('button', { name: 'Pause' }).click();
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
  const before = await page.locator('.dock-state small').innerText();
  fs.writeFileSync(path.join(FLAGS, 'kill'), '');
  const started = Date.now();
  while (!fs.existsSync(path.join(FLAGS, 'down'))) await sleep(40);
  await expect(page.locator('.link-state')).toContainText('Reconnecting', { timeout: 3000 });
  await expect(page.locator('[data-not-current="true"]')).toHaveCount(1);
  await expect(page.locator('.not-current-note')).toContainText('values are not current');
  expect(await contrastViolations(page)).toEqual([]);
  expect(Date.now() - started).toBeLessThan(6000);
  fs.writeFileSync(path.join(FLAGS, 'up'), '');
  while (!fs.existsSync(path.join(FLAGS, 'ready'))) await sleep(40);
  await expect(page.locator('.link-state')).toContainText('Paused by a backend restart', {
    timeout: 20000,
  });
  await page.getByRole('button', { name: 'Play' }).click();
  await expect(page.locator('.dock-state small')).toContainText('t = 600 s', { timeout: 30000 });
  await expect(page.locator('.dock-state b')).toHaveText('Paused');
  await page.getByRole('button', { name: 'Play' }).click();
  await expect(page.getByText('One failed, one completed and one unconfirmed')).toBeVisible({
    timeout: 30000,
  });
  expect(await page.locator('.link-state').innerText()).toBe('Ended');
  expect(before).not.toBe(await page.locator('.dock-state small').innerText());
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
  await expect(p2.locator('.command-results')).not.toContainText('Limit reached. Repe');
  expect(startCalls.length).toBeGreaterThanOrEqual(4);
  await p2.unroute('**/start');
  await p2.close();
});

test('looks, contrast, keyboard and nothing forbidden on the page or in requests', async ({
  browser,
}) => {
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
    expect(await contrastViolations(page)).toEqual([]);
    expect(consoleErrors).toEqual([]);
    for (const h of await page.locator('th.vehicle-head').all()) await expect(h).toBeVisible();
    expect(await page.locator('th.vehicle-head').count()).toBe(3);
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
});
