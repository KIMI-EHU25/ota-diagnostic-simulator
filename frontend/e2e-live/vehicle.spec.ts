import { expect, test } from '@playwright/test';
import {
  API,
  LIVE,
  VIRTUAL_TIME,
  cancelAll,
  contrastViolations,
  killBackend,
  openLive,
  sessionsOf,
  startBackend,
  startRun,
  storedOf,
} from './support/live';
import {
  cutStreams,
  drawn,
  fact,
  letStreamsBeCut,
  memoryOf,
  newSession,
  ownerEpoch,
  readout,
  requestsOf,
  saidByComparison,
  saidByVehicle,
  vehicleUrl,
} from './support/vehicle';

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
  // No word of the lists is broken: every word of a cell stands in one line.
  await page.getByText('The same as a table').click();
  const broken = await page.evaluate(() => {
    const found: string[] = [];
    for (const cell of document.querySelectorAll('.table-scroll th, .table-scroll td')) {
      const texts = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
      for (let node = texts.nextNode(); node !== null; node = texts.nextNode())
        for (const word of node.textContent!.matchAll(/\S+/g)) {
          const range = document.createRange();
          range.setStart(node, word.index);
          range.setEnd(node, word.index + word[0].length);
          if (new Set([...range.getClientRects()].map((one) => Math.round(one.top))).size > 1)
            found.push(word[0]);
        }
    }
    return [...new Set(found)];
  });
  expect(broken).toEqual([]);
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
  expect((await contrastViolations(page)).violations).toEqual([]);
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
  const page = await browser.newPage();
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.chart-area')).toBeVisible();
  // The page follows the rest of the run.  From the moment in which both limits are reached its
  // memory and its size have to stay as they are.
  const full: { page: number; elements: number }[] = [];
  const running = async () => (await sessionsOf([id]))[0].runner_state === 'RUNNING';
  while (await running()) {
    if ((await page.locator('[data-left-out]').count()) > 0)
      full.push({
        page: (await memoryOf(page)).page,
        elements: await page.evaluate(() => document.querySelectorAll('*').length),
      });
    await page.waitForTimeout(500);
  }
  await over(id, 150_000);
  if (full.length >= 6) {
    const third = Math.floor(full.length / 3);
    const least = (part: typeof full) => Math.min(...part.map((one) => one.page));
    expect(least(full.slice(-third))).toBeLessThan(least(full.slice(0, third)) + 3);
    expect(full.at(-1)!.elements).toBeLessThan(full[0].elements + 100);
  }
  const reports = await reportsOf(id);
  expect(reports.at(-1)!.source_sim_ms).toBeGreaterThan(13_000_000);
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

test('the page of one vehicle and the comparison say the same, field by field', async ({
  browser,
}) => {
  const context = await browser.newContext();
  const comparison = await context.newPage();
  await openLive(comparison);
  const ids = await startRun(comparison);
  const link = comparison.locator('.link-state');
  await comparison.getByRole('button', { name: '120x' }).click();
  const codes = await comparison
    .locator('th.vehicle-head')
    .evaluateAll((all) => all.map((one) => (one as HTMLElement).dataset.vehicle!));
  const still = async (word: string) => {
    if (word !== 'Ended') {
      const take = comparison.getByRole('button', { name: 'Continue here' });
      if ((await take.count()) > 0) await take.click();
      await expect(link).toHaveText('Live link', { timeout: 40_000 });
    }
    await expect(comparison.locator('.dock-state b')).toHaveText(word, { timeout: VIRTUAL_TIME });
  };
  const events = async () =>
    (await Promise.all(ids.map(storedOf))).map((stored) => stored.events.length);
  const one = await context.newPage();
  await letStreamsBeCut(one);
  const log = requestsOf(one);
  const agree = async (id: string, moment: string) => {
    const page = one.locator('.link-state');
    await expect(page).toHaveText(/^(Live link|Ended)$/, { timeout: 40_000 });
    await expect(one.locator('[data-reading]')).toHaveCount(0);
    const code = codes[ids.indexOf(id)];
    const [there, here] = [await saidByComparison(comparison, code), await saidByVehicle(one)];
    expect({ moment, code, ...here }).toEqual({ moment, code, ...there });
    return here;
  };
  const eachAgrees = async (moment: string) => {
    const said = [];
    for (const id of ids) {
      await one.goto(vehicleUrl(id));
      said.push(await agree(id, moment));
    }
    return said;
  };

  // 1. At the stop: one display behind, one stalled, one without reports.
  await still('Paused');
  const stored = await events();
  const epoch = ownerEpoch();
  const atStop = await eachAgrees('at the stop');
  // The order of the three conditions is another one in each run.
  const placeOf = (code: string) =>
    atStop.findIndex((said) => said.findings.some((finding) => finding.code === code));
  const [behind, stalled, silent] = [
    'PROGRESS_REPORTING_MISMATCH',
    'DOWNLOAD_STALLED',
    'TELEMETRY_STALE',
  ].map(placeOf);
  expect([behind, stalled, silent].sort()).toEqual([0, 1, 2]);
  expect(atStop[silent].assessment).toBe('UNKNOWN');
  expect(atStop[silent].throughput).toEqual({ known: false, value: '10 Mbps', at: 't = 400 s' });
  // 2. Reloaded, from one page to the other, and a second page of the same vehicle.
  await one.goto(vehicleUrl(ids[silent]));
  await one.reload();
  await agree(ids[silent], 'reloaded');
  const second = await context.newPage();
  await second.goto(vehicleUrl(ids[silent]));
  await expect(second.locator('.link-state')).toHaveText('Live link');
  expect(await saidByVehicle(second)).toEqual(atStop[silent]);
  await second.close();
  await one.bringToFront();
  // 3. The connection is away for a moment.
  await one.goto(vehicleUrl(ids[stalled]));
  await agree(ids[stalled], 'before the cut');
  const streams = () => log.filter((line) => line === 'GET stream').length;
  const opened = streams();
  await cutStreams(one);
  await expect.poll(streams).toBe(opened + 1);
  await agree(ids[stalled], 'after the cut');
  // Until here somebody only looked: nothing was sent, stored or taken over.
  expect(await events()).toEqual(stored);
  expect(ownerEpoch()).toBe(epoch);
  // 4. The backend is killed and started again.
  await killBackend();
  await expect(one.locator('.link-state')).toContainText('Reconnecting', { timeout: 20_000 });
  await startBackend();
  await agree(ids[stalled], 'after the restart');
  await still('Paused');
  await eachAgrees('after the restart, each');
  // 5. Resumed and paused somewhere, then to the three ends with a finding that is only history.
  await still('Paused');
  await comparison.getByRole('button', { name: 'Play', exact: true }).click();
  await comparison.waitForTimeout(400);
  await comparison.getByRole('button', { name: 'Pause', exact: true }).click();
  await still('Paused');
  await eachAgrees('paused after the stop');
  await still('Paused');
  await comparison.getByRole('button', { name: 'Play', exact: true }).click();
  await still('Ended');
  const ends = await eachAgrees('at the end');
  expect(ends[behind].findings[0].history).toHaveLength(2);
  expect(ends[behind].conclusion).toContain('Completed, confirmed');
  expect(log.filter((line) => !line.startsWith('GET '))).toEqual([]);
  await context.close();
});

test('healthy: completed at 1055 s, no retry, no finding, one change of the version', async ({
  browser,
}) => {
  const id = await newSession('healthy', 'instant');
  await over(id);
  const events = (await storedOf(id)).events as unknown as {
    event_type: string;
    sample: { reported_version: string; retries: number } | null;
  }[];
  const versions = events.flatMap((event) => event.sample?.reported_version ?? []);
  expect(versions.filter((version, at) => version !== versions[at - 1])).toEqual([
    'SYN-1.4.0',
    'SYN-1.5.0',
  ]);
  expect(new Set(events.flatMap((event) => event.sample?.retries ?? []))).toEqual(new Set([0]));
  expect(events.filter((event) => event.event_type.startsWith('FINDING_'))).toEqual([]);
  const page = await browser.newPage();
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.link-state')).toHaveText('Ended');
  await expect(page.locator('.conclusion')).toContainText('Completed, confirmed');
  await expect(page.locator('[data-assessment]')).toHaveText('Normal Supported');
  await expect(fact(page, 'version')).toContainText('SYN-1.5.0');
  await expect(fact(page, 'retries')).toContainText(/0\s*in the final report at t = 1055 s/);
  await expect(page.locator('.finding')).toHaveCount(0);
  await expect(page.locator('.stages li')).toHaveText([
    /^Idle/,
    /^Update available/,
    /^Precheck/,
    /^Connecting/,
    /^Downloading.*t = 0 s$/s,
    /^Verifying.*t = 800 s$/s,
    /^Ready to install.*t = 860 s$/s,
    /^Installing.*t = 865 s$/s,
    /^Post-install check.*t = 1045 s$/s,
    /^Completed.*t = 1055 s$/s,
  ]);
  await page.close();
});

test('silent until 650 s: nothing is concluded about it later, completed only with the last report', async ({
  browser,
}) => {
  const page = await browser.newPage();
  // Every change of what a person can read, with the virtual second it belongs to.
  await page.addInitScript(() => {
    const seen: unknown[] = [];
    Object.assign(window, { seen });
    const look = () => {
      const text = (what: string) =>
        document.querySelector<HTMLElement>(what)?.textContent?.replace(/\s+/g, ' ').trim() ?? '';
      const at = /State at t = (-?\d+)/.exec(text('.page-head .sub'));
      if (at === null || document.querySelector('.is-not-current')) return;
      seen.push({
        t: Number(at[1]),
        stage: text('[data-fact="stage"] .fact-value'),
        assessment: text('.assessment-state'),
        conclusion: text('.conclusion'),
        findings: [...document.querySelectorAll<HTMLElement>('.finding')].map(
          (one) => `${one.dataset.finding} ${one.dataset.status}`,
        ),
      });
    };
    new MutationObserver(look).observe(document, {
      childList: true,
      subtree: true,
      characterData: true,
    });
  });
  const id = await newSession('missing_telemetry_recovery', 120);
  await page.goto(vehicleUrl(id));
  await expect(page.locator('.link-state')).toHaveText('Ended', { timeout: VIRTUAL_TIME });
  await expect(page.locator('.conclusion')).toContainText('Completed, confirmed');
  const seen = await page.evaluate(
    () =>
      (
        window as unknown as {
          seen: {
            t: number;
            stage: string;
            assessment: string;
            conclusion: string;
            findings: string[];
          }[];
        }
      ).seen,
  );
  const during = seen.filter(({ t }) => t >= 415 && t < 655);
  expect(during.length).toBeGreaterThan(5);
  for (const one of during)
    expect(one).toMatchObject({
      stage: 'Unknown now',
      assessment: 'Unknown',
      findings: ['TELEMETRY_STALE OPEN'],
    });
  const after = seen.filter(({ t }) => t >= 655);
  expect(after.length).toBeGreaterThan(5);
  for (const one of after) expect(one.findings).toEqual(['TELEMETRY_STALE RESOLVED']);
  for (const one of seen.filter(({ t }) => t < 1055))
    expect(`${one.stage} ${one.conclusion}`).not.toContain('Completed');
  // The log names the end of the gap, and no line of the charts crosses it.
  await page.getByRole('button', { name: 'No current reports' }).click();
  await expect(page.locator('.finding-history')).toContainText('Opened at t = 415 s');
  await expect(page.locator('.finding-history')).toContainText('Recovered at t = 655 s');
  await expect(page.locator('[data-curve="throughput"] polyline')).toHaveCount(2);
  await page.close();
});
