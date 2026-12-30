import { expect, test, type BrowserContext, type Page } from '@playwright/test';
import {
  API,
  ENDS,
  byOutcome,
  cancelAll,
  killBackend,
  openLive,
  runIds,
  saveAll,
  saveReport,
  startBackend,
  startRun,
} from './support/live';

test.afterEach(cancelAll);

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });
const link = (page: Page) => page.locator('.link-state');
const ID = '[0-9a-f-]{36}';

/** Everything the page may ask for.  Whatever is not here must not be asked. */
const ALLOWED = [
  /^GET \/live\.html(\?run=[0-9a-f,-]+)?$/,
  /^GET \/assets\/[\w.-]+\.(js|css)$/,
  /^POST \/api\/v1\/comparisons\/50$/,
  new RegExp(`^POST /api/v1/sessions/${ID}/(start|pause|resume)$`),
  new RegExp(`^PATCH /api/v1/sessions/${ID}/speed$`),
  new RegExp(`^GET /api/v1/sessions/${ID}/diagnostics$`),
  new RegExp(`^GET /api/v1/sessions/${ID}/stream\\?numbering=public-1&after=\\d+$`),
  new RegExp(`^GET /api/v1/sessions/${ID}/events\\?limit=200&after_event_id=\\d+$`),
  new RegExp(`^GET /api/v1/sessions/${ID}/report\\?format=(html|json)$`),
];
/** The fields that only the hidden side of a session has. */
const HIDDEN_FIELDS = [
  'scenario_slug',
  'scenario_title',
  'scenario_id',
  'seed',
  'config',
  'internal_outcome',
  'failure_reason',
  'installed_version',
  'transitions',
];

/** Writes down every address, every body and every answer, streams included. */
async function writeDown(context: BrowserContext) {
  const asked: string[] = [];
  const sent: string[] = [];
  const answers = new Map<string, string>();
  context.on('request', (request) => {
    const url = new URL(request.url());
    asked.push(`${request.method()} ${url.pathname}${url.search}`);
    if (request.postData() !== null) sent.push(request.postData()!);
  });
  await context.exposeBinding('heard', (_source, path: string, text: string) => {
    answers.set(path, (answers.get(path) ?? '') + text);
  });
  await context.addInitScript(() => {
    const { heard } = window as unknown as { heard(path: string, text: string): void };
    const real = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      const response = await real(input, init);
      if (response.body === null) return response;
      const [mine, theirs] = response.body.tee();
      void (async () => {
        const reader = mine.pipeThrough(new TextDecoderStream()).getReader();
        for (;;) {
          const { value, done } = await reader.read();
          if (done) return;
          heard(new URL(String(input), location.href).pathname, value);
        }
      })().catch(() => undefined);
      const { status, headers } = response;
      return new Response(theirs, { status, headers });
    };
  });
  return { asked, sent, answers };
}

async function cells(page: Page): Promise<Record<string, Record<string, string>>> {
  return page.evaluate(() => {
    const out: Record<string, Record<string, string>> = {};
    for (const cell of document.querySelectorAll<HTMLElement>('td[data-row]'))
      (out[cell.dataset.vehicle!] ??= {})[cell.dataset.row!] = cell.innerText
        .replace(/\s+/g, ' ')
        .trim();
    return out;
  });
}

/** What the vehicle itself reported until the stop decides which words belong to it. */
async function expectedWords(id: string): Promise<{ code: string; words: string }> {
  const get = async (what: string) => (await fetch(`${API}/sessions/${id}/${what}`)).json();
  const { session, evidence } = await get('diagnostics');
  const { items } = await get(`telemetry?limit=200`);
  const last = items[items.length - 1];
  const silentFor = session.sim_ms - evidence.last_report_source_sim_ms;
  const words =
    silentFor >= 15_000
      ? 'Present state unknown'
      : Number(last.throughput_mbps) === 0
        ? 'Download stalled'
        : (last.retained_bytes * 100) / last.package_size_bytes -
              Number(last.displayed_progress_pct) >
            10
          ? 'Display behind the download'
          : 'nothing to say';
  return { code: session.synthetic_code, words };
}

/** Sentences that name such a thing without calling it the cause. */
const NOT_A_CAUSE = [
  'No network, server, vehicle or regional cause is identified.',
  'Network throughput low',
  'network, server or regional cause',
];
async function namesNoCause(page: Page): Promise<void> {
  let text = (await page.locator('main').innerText()).replace(/\s+/g, ' ');
  for (const sentence of NOT_A_CAUSE) text = text.replaceAll(sentence, '');
  expect(text.match(/[^.]*\b(server|network|region\w*|outage|CDN)\b[^.]*/gi) ?? []).toEqual([]);
}

async function stopAt600(page: Page): Promise<void> {
  await button(page, '120x').click();
  await expect(page.locator('.dock-state small')).toHaveText('t = 600 s · virtual time · 120x', {
    timeout: 20_000,
  });
  await expect(page.locator('.dock-state b')).toHaveText('Paused');
}

for (const [width, height, order] of [
  [1440, 900, [0, 1, 2]],
  [390, 844, [2, 0, 1]],
] as const) {
  test(`the whole way at ${width}x${height}: stop, look, save, resume, three ends`, async ({
    browser,
  }) => {
    const context = await browser.newContext({ viewport: { width, height } });
    const seen = await writeDown(context);
    const page = await context.newPage();
    // The backend mixes the order itself; turning its answer makes sure that both ways differ.
    await page.route('**/comparisons/50', async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      const ids: string[] = body.session_ids;
      await route.fulfill({ response, json: { ...body, session_ids: order.map((i) => ids[i]) } });
    });
    await openLive(page);
    const ids = await startRun(page);
    await stopAt600(page);

    // the stop is there again after a reload, and nothing is sent for it
    const sentBefore = seen.sent.length;
    await page.reload();
    await expect(page.locator('.dock-state small')).toContainText('t = 600 s · virtual time');
    await expect(link(page)).toHaveText('Live link');
    expect(seen.sent).toHaveLength(sentBefore);

    // every label belongs to what that vehicle reported, in every order of the columns
    const expected = Object.fromEntries(
      (await Promise.all(ids.map(expectedWords))).map(({ code, words }) => [code, words]),
    );
    expect(Object.values(expected).sort()).toEqual([
      'Display behind the download',
      'Download stalled',
      'Present state unknown',
    ]);
    const orders = new Set<string>();
    for (let turn = 0; turn < 6; turn += 1) {
      const shown = await cells(page);
      for (const [code, words] of Object.entries(expected))
        expect(shown[code].conclusion).toContain(words);
      orders.add(
        await page
          .locator('th.vehicle-head')
          .evaluateAll((all) => all.map((h) => (h as HTMLElement).dataset.vehicle).join()),
      );
      await page.getByRole('button', { name: /^Change order/ }).click();
    }
    expect(orders.size).toBe(6);

    // the three kinds of time
    const at = await cells(page);
    const codeOf = (words: string) => Object.keys(expected).find((c) => expected[c] === words)!;
    expect(at[codeOf('Display behind the download')].moving).toMatch(
      /^10 Mbps Estimate: about (19\d|20\d|21\d) s of download left, virtual time$/,
    );
    expect(at[codeOf('Download stalled')].moving).toContain('No time estimate');
    const clock = await page.locator('.last-update').innerText();
    expect(clock).toMatch(/^Last update \d\d:\d\d:\d\d, clock time$/);

    // old values: only as what they were, and no line where nothing was reported
    const old = codeOf('Present state unknown');
    expect(at[old].last).toBe('Unknown now was Downloading at t = 400 s');
    expect(at[old].owner).toBe('Unknown now was 50 % at t = 400 s (last known)');
    expect(at[old].received).toBe('Unknown now was 50 %, 500 MB at t = 400 s');
    expect(at[old].moving).toBe('Unknown now was 10 Mbps at t = 400 s No time estimate');
    expect(at[old].checks).toContain(
      'Current throughput, connection, progress and time remaining are unknown',
    );
    const chart = page.locator(`td[data-row="trace"][data-vehicle="${old}"] svg`);
    const lineEnds = await chart.locator('polyline').evaluateAll((lines) =>
      lines.map((line) => {
        const points = line.getAttribute('points')!.split(' ');
        return Number(points[points.length - 1].split(',')[0]);
      }),
    );
    const hatch = chart.locator('rect.trace-hatch');
    await expect(hatch).toHaveCount(1);
    const from = Number(await hatch.getAttribute('x'));
    const wide = Number(await hatch.getAttribute('width'));
    expect(lineEnds).toHaveLength(2);
    for (const end of lineEnds) expect(end).toBeCloseTo(from, 1);
    // 200 of 600 s without a report
    expect(wide / (from + wide - 30)).toBeCloseTo(200 / 600, 2);

    // look into the checks and the rules, then save
    for (const id of Object.keys(expected))
      await expect(
        page.locator(`td[data-row="checks"][data-vehicle="${id}"] .checks > li`),
      ).toHaveCount(5);
    await page.getByRole('button', { name: 'Show rules and limits' }).click();
    await expect(page.locator('.evidence-list').first()).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    await namesNoCause(page);
    const atStop = await saveAll(page);
    for (const { name, report } of atStop) {
      expect(name).toBe(`ota-report-${report.session.synthetic_code}-t600s.json`);
      expect(report.session.observed_outcome).toBe('PENDING');
    }
    const html = await saveReport(page, old, 'HTML');
    expect(html.name).toBe(`ota-report-${old}-t600s.html`);
    expect(html.text).toContain('The simulation is not over.');

    // resume to the three ends
    await button(page, 'Play').click();
    await expect(page.getByText('One failed, one completed and one unconfirmed')).toBeVisible({
      timeout: 30_000,
    });
    await expect(link(page)).toHaveText('Ended');
    await namesNoCause(page);
    const atEnd = await saveAll(page);
    expect(byOutcome(atEnd)).toEqual(ENDS);

    // the report from the end still has what was true at the stop, and everything after it
    for (const { report: before } of atStop) {
      const after = atEnd.find(({ report }) => report.session.id === before.session.id)!.report;
      expect(before.at_barrier!.barrier_sim_ms).toBe(640_000);
      expect(after.at_barrier).toEqual(before.at_barrier);
      expect(after.timeline.slice(0, before.timeline.length)).toEqual(before.timeline);
      const later = after.timeline.slice(before.timeline.length).map(({ kind }) => kind);
      expect(later[0]).toBe('SESSION_RESUMED');
      expect(later[later.length - 1]).toBe('SESSION_FINISHED');
    }
    await context.close();

    // nothing was asked, sent or answered that belongs to the hidden side
    expect(seen.asked.filter((line) => !ALLOWED.some((allowed) => allowed.test(line)))).toEqual([]);
    expect(seen.asked.length).toBeGreaterThan(20);
    expect([...new Set(seen.sent)].sort()).toEqual(['{"speed":120}', '{"speed":60}']);
    const scenarios = (await (await fetch(`${API}/scenarios?limit=200`)).json()).items;
    expect(scenarios).toHaveLength(5);
    const names = scenarios.flatMap(({ slug, title }: { slug: string; title: string }) => [
      slug,
      title,
    ]);
    const everything = [...seen.asked, ...seen.sent, ...seen.answers.values()].join('\n');
    expect(everything.length).toBeGreaterThan(200_000);
    expect(names.filter((name: string) => everything.includes(name))).toEqual([]);
    expect(HIDDEN_FIELDS.filter((field) => everything.includes(`"${field}":`))).toEqual([]);
    // The silent vehicle did complete in truth; no answer about it may let that out.
    const silent = atEnd.find(({ report }) => report.session.observed_outcome === 'UNCONFIRMED')!;
    const about = [...seen.answers].filter(([path]) => path.includes(silent.report.session.id));
    expect(about.length).toBeGreaterThan(2);
    for (const [path, text] of about)
      expect(
        /(?<!NOT_)COMPLETED/.test(text) || text.includes('"reported_version":"SYN-1.5.0"'),
        path,
      ).toBe(false);
  });
}

test('backend killed between 600 and 700 and started in the same second: the same three ends', async ({
  browser,
}) => {
  const page = await browser.newPage();
  await openLive(page);
  await startRun(page);
  await stopAt600(page);
  await button(page, '30x').click();
  await expect(page.locator('.command-results')).toContainText('Speed 30x:');
  await button(page, 'Play').click();
  const ids = runIds(page);
  const now = (): Promise<{ sim_ms: number; runner_state: string }[]> =>
    Promise.all(ids.map(async (id) => (await fetch(`${API}/sessions/${id}`)).json()));
  await expect
    .poll(async () => Math.min(...(await now()).map(({ sim_ms }) => sim_ms)), { intervals: [50] })
    .toBeGreaterThan(655_000);
  await killBackend();
  const killedAt = Date.now();
  const starting = startBackend();
  expect(Date.now() - killedAt).toBeLessThan(1_000);
  await expect(link(page)).toContainText('Reconnecting', { timeout: 3_000 });
  const clock = page.locator('.last-update');
  await expect(clock).toContainText('clock time. The values are from then.');
  await starting;
  await expect(link(page)).toHaveText('Paused by a backend restart — press Play to go on', {
    timeout: 20_000,
  });
  for (const { sim_ms, runner_state } of await now()) {
    expect(runner_state).toBe('RESTART_PAUSED');
    expect(sim_ms).toBeGreaterThan(640_000);
    expect(sim_ms).toBeLessThan(740_000);
  }
  await button(page, '120x').click();
  await button(page, 'Play').click();
  await expect(page.getByText('One failed, one completed and one unconfirmed')).toBeVisible({
    timeout: 30_000,
  });
  const reports = await saveAll(page);
  expect(byOutcome(reports)).toEqual(ENDS);
  for (const { report } of reports)
    expect(report.timeline.map(({ kind }) => kind)).toContain('RESTART_PAUSED');
  await page.close();
});

test('a report can be saved while the run goes on and names its own moment', async ({
  browser,
}) => {
  const context = await browser.newContext();
  const page = await context.newPage();
  await openLive(page);
  await startRun(page);
  // a window without streams saves it as well
  const other = await context.newPage();
  await openLive(other, page.url());
  await expect(link(page)).toContainText('The live connection is in another window.');
  const saved = await saveAll(page);
  const last = saved[saved.length - 1];
  const { report } = last;
  const began = report.evidence.download_started_sim_ms;
  expect(report.session.runner_state).toBe('RUNNING');
  const moment = began === null ? '' : `-t${Math.floor((report.cutoff_sim_ms - began) / 1000)}s`;
  expect(last.name).toBe(`ota-report-${report.session.synthetic_code}${moment}.json`);
  await expect(page.locator('.command-results')).toContainText(`saved as ${last.name}`);
  await expect(link(page)).toContainText('The live connection is in another window.');
  await context.close();
});
