import { expect, test } from '@playwright/test';
import {
  API,
  LIVE,
  VIRTUAL_TIME,
  cancelAll,
  contrastViolations,
  openLive,
  sessionsOf,
  startRun,
  storedOf,
} from './support/live';
import { drawn, fact, newSession, readout, requestsOf, vehicleUrl } from './support/vehicle';

/**
 * A slow download of 13,333 s at 0.6 Mbps, with one finding that opens at its beginning.  Its
 * simulation takes a minute, so it runs beside the other tests of this file.
 */
let longRun = '';
test.beforeAll(async () => {
  longRun = await newSession('healthy', 'instant', { bandwidth_mbps: '0.6' });
});
test.afterEach(() => cancelAll([longRun]));
test.afterAll(() => cancelAll());

const over = (id: string, timeout = VIRTUAL_TIME) =>
  expect.poll(async () => (await sessionsOf([id]))[0].runner_state, { timeout }).toBe('FINISHED');
interface Report {
  source_sequence: number;
  source_sim_ms: number;
  throughput_mbps: string;
  retries: number;
  latency_ms: number | null;
}
const reportsOf = async (id: string) =>
  (await storedOf(id)).events.flatMap((event) =>
    event.sample === null ? [] : [event.sample as unknown as Report],
  );

test('from the head of a column to one vehicle and back to the same run', async ({ browser }) => {
  const page = await browser.newPage();
  await openLive(page);
  const ids = await startRun(page);
  const head = page.locator('th.vehicle-head').nth(1);
  const code = (await head.getAttribute('data-vehicle'))!;
  await head.getByRole('link', { name: 'In detail' }).click();
  await expect(page.locator('h1')).toHaveText(code);
  const search = new URL(page.url()).searchParams;
  expect(search.get('session')).toBe(ids[1]);
  expect(search.get('run')).toBe(ids.join(','));
  await expect(page.locator('.link-state')).toHaveText('Live link');
  await expect(page.locator('[data-run]')).toHaveText(/^Running\. Requested 60x, /);
  await page.getByRole('link', { name: 'Back to the comparison' }).click();
  await expect(page.locator('th.vehicle-head')).toHaveCount(3);
  expect(new URL(page.url()).searchParams.get('run')).toBe(ids.join(','));
  // The browser's own way back and forward shows the same two views.
  await page.goBack();
  await expect(page.locator('h1')).toHaveText(code);
  await page.goForward();
  await expect(page.locator('th.vehicle-head')).toHaveCount(3);
  await page.close();
});

test('a session that is not there gives one clear sentence and no state', async ({ browser }) => {
  const page = await browser.newPage();
  const log = requestsOf(page);
  await page.goto(vehicleUrl('00000000-0000-4000-8000-000000000000'));
  await expect(page.getByRole('alert')).toContainText(
    'There is no session with this address on this backend.',
  );
  await expect(page.locator('[data-fact], [data-assessment]')).toHaveCount(0);
  expect(new Set(log)).toEqual(new Set(['GET diagnostics']));
  await page.goto(`${LIVE}?session=nonsense`);
  await expect(page.getByRole('heading', { name: 'The address is not a run' })).toBeVisible();
  await page.close();
});

test('the values of a stalled vehicle, readable, also on a phone', async ({ browser }) => {
  const id = await newSession('actual_stall', 'instant');
  await over(id);
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await expect(fact(page, 'received')).toContainText('50 %');
  await expect(fact(page, 'throughput')).toContainText('0 Mbps');
  await expect(fact(page, 'stage')).toContainText('Failed');
  await expect(page.locator('.stages li')).toHaveText([
    /^Idle/,
    /^Update available/,
    /^Precheck/,
    /^Connecting/,
    /^Downloading ?first reported at t = 0 s$/,
    /^Failed ?first reported at t = 700 s$/,
  ]);
  const policy = (await (await fetch(`${API}/sessions/${id}/diagnostics`)).json()).policy;
  await expect(page.locator('[data-policy="hash"]')).toHaveText(policy.hash);
  await expect(page.locator('[data-setting]')).toHaveCount(
    Object.keys(policy.parameters).filter(
      (name) => !/^(policy_id|profile|version|schema_version)$/.test(name),
    ).length,
  );
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  const contrast = await contrastViolations(page);
  expect(contrast.violations).toEqual([]);
  expect(contrast.count).toBeGreaterThan(80);
  await page.close();
});

test('looking changes nothing: no command, no new event, no new session, no new owner', async ({
  browser,
}) => {
  const id = await newSession('actual_stall', 'instant');
  await over(id);
  const everything = async () => ({
    sessions: (await (await fetch(`${API}/sessions?limit=200`)).json()).items.filter(
      (one: { id: string }) => one.id !== longRun,
    ),
    events: (await storedOf(id)).events,
    ready: await (await fetch(`${API}/health/ready`)).json(),
  });
  const before = await everything();
  const page = await browser.newPage();
  const log = requestsOf(page);
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await page.reload();
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await page.getByRole('link', { name: 'To the live comparison' }).click();
  await expect(page.getByRole('button', { name: 'Compare 50% Conditions' })).toBeVisible();
  await page.close();
  expect(log.length).toBeGreaterThan(0);
  expect(log.filter((line) => !line.startsWith('GET '))).toEqual([]);
  expect(await everything()).toEqual(before);
});

test('one cursor for four charts, by pointer and by keys, and the same as a table', async ({
  browser,
}) => {
  const id = await newSession('missing_telemetry_recovery', 'instant');
  await over(id);
  const reports = await reportsOf(id);
  const began = 40_000;
  const page = await browser.newPage();
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.link-state')).toHaveText('Ended');
  const charts = page.getByRole('slider', { name: 'Virtual second for all four charts' });
  const cursors = () =>
    page
      .locator('[data-cursor]')
      .evaluateAll((all) => all.map((one) => (one as HTMLElement).dataset.cursor));
  // By pointer: whatever second it is, all four charts and the readout have the same one.
  const box = (await charts.boundingBox())!;
  for (const share of [0.2, 0.55, 0.9]) {
    await charts.hover({ position: { x: box.width * share, y: 200 } });
    const { at, note, values } = await readout(page);
    const second = Number(at.match(/^t = (-?\d+) s$/)![1]);
    expect(await cursors()).toEqual(Array(4).fill(String(second)));
    const report = reports.find((one) => one.source_sim_ms === began + second * 1000);
    if (report === undefined) {
      expect(new Set(Object.values(values))).toEqual(new Set(['no report']));
      const last = reports.filter((one) => one.source_sim_ms < began + second * 1000).at(-1)!;
      const age = (began + second * 1000 - last.source_sim_ms) / 1000;
      expect(note).toBe(`No report in this second. The last one was ${age} s old then.`);
    } else {
      expect(values.throughput).toBe(`${Number(report.throughput_mbps)} Mbps`);
    }
  }
  await page.mouse.move(5, 5);
  expect(await cursors()).toEqual([]);
  // By keys: from the end to the beginning, then report by report over the silence.
  await charts.focus();
  await page.keyboard.press('Home');
  expect((await readout(page)).at).toBe('t = -40 s');
  for (let n = 0; n < 7; n += 1) await page.keyboard.press('PageUp');
  expect((await readout(page)).at).toBe('t = 380 s');
  for (let n = 0; n < 4; n += 1) await page.keyboard.press('Shift+ArrowRight');
  expect(await readout(page)).toMatchObject({
    at: 't = 400 s',
    values: { throughput: '10 Mbps', received: '50 %', displayed: '50 %', retries: '0' },
  });
  await page.keyboard.press('ArrowRight');
  expect(await readout(page)).toMatchObject({
    at: 't = 401 s',
    note: 'No report in this second. The last one was 1 s old then.',
    values: { latency: 'no report' },
  });
  expect(await charts.getAttribute('aria-valuetext')).toBe(
    't = 401 s. No report in this second. The last one was 1 s old then.',
  );
  await page.keyboard.press('Shift+ArrowRight');
  expect((await readout(page)).at).toBe('t = 650 s');
  // The table has every report once and names the time without reports.
  await page.getByText('The same as a table').click();
  const table = page.getByRole('region', { name: 'Reports as a table' });
  await expect(table.locator('tbody th')).toHaveCount(reports.length);
  await expect(table.locator('[data-between]')).toHaveText(
    'Reports are missing between t = 400 s and t = 650 s. ',
  );
  await page.close();
});

test('an opened finding marks its reports in all charts, and no filter changes that', async ({
  browser,
}) => {
  const id = await newSession('stale_display', 'instant');
  await over(id);
  const { findings } = (await (await fetch(`${API}/sessions/${id}/diagnostics`)).json()) as {
    findings: { sample_refs: number[]; evidence_history: { sample_refs: number[] }[] }[];
  };
  const named = findings
    .flatMap((one) => [one, ...one.evidence_history])
    .flatMap((one) => one.sample_refs);
  const wanted = [...new Set(named)].sort((a, b) => a - b);
  const page = await browser.newPage();
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.link-state')).toHaveText('Ended');
  expect((await drawn(page)).marks).toEqual([[], [], [], []]);
  await page.getByRole('button', { name: 'Display behind the download' }).click();
  await expect.poll(async () => (await drawn(page)).marks).toEqual(Array(4).fill(wanted));
  await expect(page.locator('[data-line="began"]')).toHaveText(/t = 485 s$/);
  await expect(page.locator('[data-line="confirmed"]')).toHaveText(/t = 515 s$/);
  await expect(page.locator('[data-there="false"]')).toHaveCount(0);
  const evidence = await page.locator('.finding').innerText();
  const all = (await drawn(page)).lines;
  await page.getByLabel('Severity').selectOption({ label: 'Medium' });
  await expect(page.locator('.log tbody tr')).toHaveCount(2);
  await page.getByLabel('Severity').selectOption({ label: 'All' });
  await page.getByLabel('Type').selectOption({ label: 'Report received' });
  await page.getByLabel('From t =').fill('500');
  await page.getByLabel('to t =', { exact: true }).fill('520');
  await expect(page.locator('.log tbody tr')).toHaveCount(5);
  expect((await drawn(page)).marks).toEqual(Array(4).fill(wanted));
  expect(await page.locator('.finding').innerText()).toBe(evidence);
  await page.getByRole('button', { name: 'Show all' }).click();
  await expect(page.locator('.log tbody tr')).toHaveCount(all);
  await page.close();
});

test('after 13,000 s the page holds 1,200 points and 500 lines, and the evidence is whole', async ({
  browser,
}) => {
  const id = longRun;
  // Only waiting for a state: how long the simulation needs says nothing about the page.
  await over(id, 150_000);
  const reports = await reportsOf(id);
  expect(reports.at(-1)!.source_sim_ms).toBeGreaterThan(13_000_000);
  const page = await browser.newPage();
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.link-state')).toHaveText('Ended', { timeout: 30_000 });
  const { curves, lines } = await drawn(page);
  for (const [curve, places] of Object.entries(curves)) {
    expect([curve, places <= 1200]).toEqual([curve, true]);
    expect([curve, places > 600]).toEqual([curve, true]);
  }
  expect(lines).toBe(500);
  const kept = curves.throughput;
  await expect(page.locator('[data-left-out]')).toHaveAttribute(
    'data-left-out',
    String(reports.length - kept),
  );
  await expect(page.locator('.stages li').last()).toHaveText(/^Completed/);
  await page.getByRole('button', { name: 'Slow download' }).click();
  await expect(page.locator('[data-there="true"]').first()).toBeVisible();
  await expect(page.locator('[data-there="false"]')).toHaveCount(0);
  await page.close();
});
