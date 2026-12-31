import { expect, test, type Locator, type Page } from '@playwright/test';
import {
  activeName,
  cell,
  codesAtBarrier,
  columnSnapshot,
  conclusions,
  dockTop,
  endOutcomes,
  endTitle,
  gotoReady,
  headerCodes,
  nextCheckFor,
  thresholdTextFor,
  trackConsole,
  tabUntil,
  trackRequests,
  uncertaintyFor,
  waitForPlaying,
} from './support/ui';

const BARRIER_HEADING = 'All three owners last saw 50 %, under three different conditions';
const END_HEADING = 'One failed, one completed and one unconfirmed';
const AT_400_HEADING = 'All three owners report 50 %, and no finding is open.';

function outcomeCode(outcome: string): string {
  const found = Object.entries(endOutcomes()).find(([, value]) => value === outcome);
  if (!found) throw new Error(`no vehicle ended ${outcome}`);
  return found[0];
}

test('opens at the 600 s barrier paused with three conclusions and the required numbers', async ({
  page,
}) => {
  const consoleErrors = trackConsole(page);
  await gotoReady(page);

  await expect(page.locator('h1')).toHaveText(BARRIER_HEADING);
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'paused');
  const codes = codesAtBarrier();
  const stall = codes.DOWNLOAD_STALLED;
  const mismatch = codes.PROGRESS_REPORTING_MISMATCH;
  const stale = codes.TELEMETRY_STALE;

  await expect(page.locator('thead th.vehicle-head[data-vehicle]')).toHaveCount(3);
  expect(await conclusions(page)).toEqual({
    [stall]: 'Download stalled',
    [mismatch]: 'Display behind the download',
    [stale]: 'Present state unknown',
  });

  // The stalled vehicle: fresh reports, zero throughput, no retained-byte progress.
  await expect(cell(page, stall, 'conclusion')).toContainText(
    'No new bytes for 200 s, while reports keep arriving.',
  );
  await expect(cell(page, stall, 'conclusion')).toContainText(
    'High severity, since t = 400 s, confirmed at t = 520 s',
  );
  await expect(cell(page, stall, 'owner')).toContainText('50 %');
  await expect(cell(page, stall, 'received')).toContainText('50 %');
  await expect(cell(page, stall, 'received')).toContainText('500 of 1,000 MB');
  await expect(cell(page, stall, 'moving')).toContainText('0 Mbps');
  await expect(cell(page, stall, 'moving')).toContainText('No time estimate');
  await expect(cell(page, stall, 'age')).toContainText('0 s');
  await expect(cell(page, stall, 'last')).toContainText('Downloading');
  await expect(cell(page, stall, 'last')).toContainText('Connected');
  await expect(cell(page, stall, 'moving')).toHaveAttribute('data-key-evidence', 'true');
  await expect(cell(page, stall, 'moving')).not.toHaveClass(/is-unknown/);

  // The display-mismatch vehicle: the two progresses have different numbers and bars.
  await expect(cell(page, mismatch, 'conclusion')).toContainText(
    '75 % received, 50 % displayed, still downloading.',
  );
  await expect(cell(page, mismatch, 'conclusion')).toContainText(
    'Medium severity, since t = 485 s',
  );
  await expect(cell(page, mismatch, 'conclusion')).toContainText('confirmed at t = 515 s');
  await expect(cell(page, mismatch, 'owner')).toContainText('50 %');
  await expect(cell(page, mismatch, 'received')).toContainText('75 %');
  await expect(cell(page, mismatch, 'received')).toContainText('750 of 1,000 MB');
  await expect(cell(page, mismatch, 'moving')).toContainText('10 Mbps');
  await expect(cell(page, mismatch, 'moving')).toContainText('No time estimate');
  await expect(cell(page, mismatch, 'received')).toHaveAttribute('data-key-evidence', 'true');
  await expect(cell(page, mismatch, 'received')).toContainText('Key evidence');

  // The missing-telemetry vehicle: nothing current may look like zero or like a measurement.
  await expect(cell(page, stale, 'conclusion')).toContainText('Present state unknown');
  await expect(cell(page, stale, 'conclusion')).toContainText('No current reports');
  await expect(cell(page, stale, 'conclusion')).toContainText(
    'Medium severity, since t = 415 s, confirmed at t = 415 s',
  );
  await expect(cell(page, stale, 'owner')).toContainText('Unknown now');
  await expect(cell(page, stale, 'owner')).toContainText('was 50 % at t = 400 s');
  await expect(cell(page, stale, 'received')).toContainText('Unknown now');
  await expect(cell(page, stale, 'received')).toContainText('was 50 %, 500 MB at t = 400 s');
  await expect(cell(page, stale, 'moving')).toContainText('Unknown now');
  await expect(cell(page, stale, 'moving')).toContainText('was 10 Mbps at t = 400 s');
  await expect(cell(page, stale, 'moving')).not.toContainText(/\b0 Mbps/);
  await expect(cell(page, stale, 'moving')).not.toContainText('—');
  await expect(cell(page, stale, 'age')).toContainText('200 s');
  await expect(cell(page, stale, 'age')).toContainText('Received at t = 400 s');
  await expect(cell(page, stale, 'last')).toContainText('Unknown now');
  await expect(cell(page, stale, 'last')).toContainText('was Downloading at t = 400 s');
  await expect(cell(page, stale, 'age')).toHaveAttribute('data-key-evidence', 'true');
  for (const row of ['owner', 'received', 'moving', 'age', 'last']) {
    await expect(cell(page, stale, row)).toHaveClass(/is-unknown/);
  }

  // Exactly one key-evidence cell per vehicle column, on the row the code chooses.
  await expect(page.locator('[data-key-evidence="true"]')).toHaveCount(3);
  const bodyText = await page.locator('body').innerText();
  expect(bodyText).not.toMatch(/download left|seconds until/i);

  // Every check has a word, and a missing or inapplicable check is not styled as passed.
  await expect(page.locator('[data-row="checks"] [data-check]')).toHaveCount(15);
  await expect(
    cell(page, stall, 'checks').locator('[data-check="DOWNLOAD_STALLED"]'),
  ).toHaveAttribute('data-check-result', 'FAILED');
  await expect(
    cell(page, stall, 'checks').locator('[data-check="DOWNLOAD_STALLED"]'),
  ).toContainText('Failed');
  await expect(
    cell(page, stall, 'checks').locator('[data-check="NETWORK_THROUGHPUT_LOW"]'),
  ).toHaveAttribute('data-check-result', 'NOT_COMPLETED');
  await expect(
    cell(page, stall, 'checks').locator('[data-check="NETWORK_THROUGHPUT_LOW"]'),
  ).toContainText('Not completed');
  await expect(cell(page, stale, 'checks').locator('[data-check="TELEMETRY_STALE"]')).toContainText(
    'Failed',
  );
  await expect(
    cell(page, stale, 'checks').locator('[data-check="DOWNLOAD_STALLED"]'),
  ).toHaveAttribute('data-check-result', 'UNAVAILABLE');
  await expect(
    cell(page, stale, 'checks').locator('[data-check="DOWNLOAD_STALLED"]'),
  ).toContainText('Unavailable');
  await expect(cell(page, stale, 'checks').locator('[data-check="DOWNLOAD_STALLED"]')).toHaveClass(
    /check-unavailable/,
  );
  await expect(
    cell(page, stale, 'checks').locator('[data-check="DOWNLOAD_STALLED"]'),
  ).not.toHaveClass(/check-passed/);
  await expect(cell(page, stall, 'conclusion')).toHaveAttribute('data-assessment', 'ABNORMAL');
  await expect(cell(page, stale, 'conclusion')).toHaveAttribute('data-assessment', 'UNKNOWN');

  const captions = await page.locator('figure.trace figcaption').allTextContents();
  expect(captions).toHaveLength(3);
  expect(captions.find((text) => text.includes(stale))).toContain('unknown');
  // The unknown period is a hatched shape, not only a word or a colour.
  await expect(page.locator(`[data-vehicle="${stale}"] .trace-hatch`)).toHaveCount(1);
  await expect(page.locator(`[data-vehicle="${stall}"] .trace-hatch`)).toHaveCount(0);
  expect(consoleErrors).toEqual([]);
});

test('at 400 s all three report the same values and no finding is open', async ({ page }) => {
  await gotoReady(page);
  await page.getByRole('button', { name: '400 s', exact: true }).click();
  await expect(page.locator('h1')).toHaveText(AT_400_HEADING);
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'paused');

  const codes = await headerCodes(page);
  expect(codes).toHaveLength(3);
  expect(await conclusions(page)).toEqual(
    Object.fromEntries(codes.map((code) => [code, 'Progress confirmed by current evidence'])),
  );
  for (const code of codes) {
    await expect(cell(page, code, 'owner')).toContainText('50 %');
    await expect(cell(page, code, 'received')).toContainText('50 %');
    await expect(cell(page, code, 'received')).toContainText('500 of 1,000 MB');
    await expect(cell(page, code, 'moving')).toContainText('10 Mbps');
    await expect(cell(page, code, 'age')).toContainText('0 s');
    await expect(cell(page, code, 'last')).toContainText('Downloading');
    await expect(cell(page, code, 'conclusion')).toContainText(
      'Fresh evidence is sufficient and no supported abnormal observation is active.',
    );
    await expect(cell(page, code, 'conclusion')).toHaveAttribute(
      'data-assessment',
      'NORMAL_SUPPORTED',
    );
    await expect(cell(page, code, 'checks').locator('[data-check-result="PASSED"]')).toHaveCount(5);
    await expect(cell(page, code, 'checks').locator('.check-passed')).toHaveCount(5);
  }
  await expect(page.locator('[data-key-evidence="true"]')).toHaveCount(0);
  const tableText = await page.locator('table.matrix').innerText();
  for (const title of ['Display behind the download', 'No current reports']) {
    expect(tableText).not.toContain(title);
  }
  await expect(page.locator('thead th.vehicle-head')).toHaveCount(3);
});

test('the assessed page keeps the four levels in order and shows the observed window', async ({
  page,
}) => {
  await gotoReady(page);
  const firstCode = (await headerCodes(page))[0];
  const rowOrder = await page
    .locator(`td[data-vehicle="${firstCode}"]`)
    .evaluateAll((cells) => cells.map((element) => element.getAttribute('data-row')));
  expect(rowOrder).toEqual([
    'owner',
    'received',
    'moving',
    'age',
    'last',
    'trace',
    'conclusion',
    'checks',
    'next',
    'tell',
  ]);

  await page.getByRole('button', { name: '0 s', exact: true }).click();
  await expect(page.locator('h1')).toHaveText(
    'All three owners report 0 %, and no finding is open.',
  );
  await expect(page.locator('td[data-row="conclusion"][data-assessment="OBSERVING"]')).toHaveCount(
    3,
  );
  for (const code of await headerCodes(page)) {
    await expect(cell(page, code, 'conclusion')).toContainText(
      'No abnormality confirmed. Still checking:',
    );
    const throughput = cell(page, code, 'checks').locator('[data-check="NETWORK_THROUGHPUT_LOW"]');
    await expect(throughput).toHaveAttribute('data-check-result', 'NOT_COMPLETED');
    await expect(throughput).toContainText('Not completed');
    await expect(throughput).toContainText('0 of 30 s observed');
  }

  await page.getByRole('button', { name: '400 s', exact: true }).click();
  await expect(
    page.locator('td[data-row="conclusion"][data-assessment="NORMAL_SUPPORTED"]'),
  ).toHaveCount(3);
});

test('nothing after 600 s is shown or requested; end and going back hide it again', async ({
  page,
  context,
}) => {
  const requests = trackRequests(page);
  await gotoReady(page);
  expect(requests.some((url) => url.includes('/recording/part-2.json'))).toBe(false);
  const beforeEnd = await page.locator('body').innerText();
  for (const future of [
    'Unconfirmed',
    'Completed, confirmed',
    'Failed, confirmed',
    'TRANSFER_TIMEOUT',
    '1055',
    '1,055',
  ]) {
    expect(beforeEnd).not.toContain(future);
  }
  expect(await page.locator('[data-row="trace"] svg').count()).toBe(3);

  await page.getByRole('button', { name: 'End', exact: true }).click();
  await expect(page.locator('h1')).toHaveText(END_HEADING);
  expect(requests.some((url) => url.includes('/recording/part-2.json'))).toBe(true);
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'ended');

  const outcomes = endOutcomes();
  const actual = await conclusions(page);
  for (const [code, outcome] of Object.entries(outcomes)) {
    expect(actual[code]).toBe(endTitle(outcome));
  }
  const failed = outcomeCode('FAILED');
  const completed = outcomeCode('COMPLETED');
  const unconfirmed = outcomeCode('UNCONFIRMED');
  const completedChecks = cell(page, completed, 'checks');
  await expect(completedChecks.locator('[data-check="FINAL_REPORT"]')).toHaveAttribute(
    'data-check-result',
    'PASSED',
  );
  await expect(completedChecks.locator('[data-check="FINAL_REPORT"]')).toContainText('Passed');
  await expect(completedChecks.locator('[data-check="TELEMETRY_STALE"]')).toHaveAttribute(
    'data-check-result',
    'NOT_APPLICABLE',
  );
  await expect(completedChecks.locator('[data-check="TELEMETRY_STALE"]')).toContainText(
    'Not applicable',
  );
  await expect(completedChecks.locator('[data-check="TELEMETRY_STALE"]')).not.toHaveClass(
    /check-passed/,
  );
  await expect(cell(page, failed, 'checks').locator('[data-check="FINAL_REPORT"]')).toContainText(
    'Failed',
  );
  await expect(cell(page, failed, 'conclusion')).toContainText('TRANSFER_TIMEOUT');
  await expect(cell(page, failed, 'conclusion')).toContainText('at t = 700 s');
  await expect(cell(page, failed, 'last')).toContainText('Failed');
  await expect(cell(page, failed, 'last')).toContainText('TRANSFER_TIMEOUT');
  await expect(cell(page, failed, 'last')).toHaveAttribute('data-key-evidence', 'true');
  await expect(cell(page, completed, 'conclusion')).toContainText('version SYN-1.5.0');
  await expect(cell(page, completed, 'conclusion')).toContainText('at t = 1055 s');
  await expect(cell(page, completed, 'last')).toContainText('Completed');
  await expect(cell(page, completed, 'last')).toHaveAttribute('data-key-evidence', 'true');
  await expect(cell(page, unconfirmed, 'conclusion')).toContainText(
    'The run ended without a confirming report. This is neither success nor failure.',
  );
  await expect(cell(page, unconfirmed, 'owner')).toContainText('Unknown now');
  await expect(cell(page, unconfirmed, 'moving')).toContainText('Unknown now');
  await expect(cell(page, unconfirmed, 'age')).toContainText('655 s');
  await expect(cell(page, unconfirmed, 'age')).toContainText('Received at t = 400 s');
  await expect(cell(page, unconfirmed, 'age')).toHaveAttribute('data-key-evidence', 'true');

  await page.getByRole('button', { name: '600 s', exact: true }).click();
  await expect(page.locator('h1')).toHaveText(BARRIER_HEADING);
  const backAt600 = await page.locator('body').innerText();
  expect(backAt600).not.toContain('Unconfirmed');
  expect(backAt600).not.toContain('Completed, confirmed');
  expect(backAt600).not.toContain('TRANSFER_TIMEOUT');
  const tableBack600 = await page.locator('table.matrix').innerText();

  const fresh = await context.newPage();
  const freshRequests = trackRequests(fresh);
  await gotoReady(fresh);
  const tableFresh600 = await fresh.locator('table.matrix').innerText();
  expect(tableBack600).toBe(tableFresh600);
  expect(freshRequests.some((url) => url.includes('/recording/part-2.json'))).toBe(false);

  await page.getByRole('button', { name: '400 s', exact: true }).click();
  await expect(page.locator('h1')).toHaveText(AT_400_HEADING);
  const tableBack400 = await page.locator('table.matrix').innerText();
  await fresh.getByRole('button', { name: '400 s', exact: true }).click();
  await expect(fresh.locator('h1')).toHaveText(AT_400_HEADING);
  expect(tableBack400).toBe(await fresh.locator('table.matrix').innerText());
  await fresh.close();
});

test('all six vehicle orders keep each vehicle intact and label the right column', async ({
  page,
}) => {
  await gotoReady(page);
  const codes = await headerCodes(page);
  const baseline = Object.fromEntries(
    await Promise.all(codes.map(async (code) => [code, await columnSnapshot(page, code)])),
  );
  const seenOrders: string[] = [];
  for (let step = 0; step < 6; step += 1) {
    const order = await headerCodes(page);
    seenOrders.push(order.join(','));
    for (const code of codes) {
      expect(await columnSnapshot(page, code)).toEqual(baseline[code]);
    }
    await page.getByRole('button', { name: /^Change order/ }).click();
  }
  expect(new Set(seenOrders).size).toBe(6);
  expect(await headerCodes(page)).toEqual(codes);
  const titles = await conclusions(page);
  expect(titles[codesAtBarrier().DOWNLOAD_STALLED]).toBe('Download stalled');
  expect(titles[codesAtBarrier().PROGRESS_REPORTING_MISMATCH]).toBe('Display behind the download');
  expect(titles[codesAtBarrier().TELEMETRY_STALE]).toBe('Present state unknown');
});

test('every visible control works: play/pause, speed, checkpoints, rules and replay', async ({
  page,
}) => {
  await gotoReady(page);
  const speed10 = page.getByRole('button', { name: '10x', exact: true });
  await expect(page.getByRole('button', { name: '60x', exact: true })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await speed10.click();
  await expect(speed10).toHaveAttribute('aria-pressed', 'true');

  const dockStatus = page.locator('.dock-state');
  await page.getByRole('button', { name: 'Play', exact: true }).click();
  await waitForPlaying(page);
  await expect(dockStatus).toContainText('Playing');
  const shownSeconds = async () =>
    Number((await dockStatus.innerText()).match(/t = (\d+(?:\.\d+)?) s/)?.[1] ?? 0);
  await expect.poll(shownSeconds).toBeGreaterThan(600);
  await page.getByRole('button', { name: 'Pause', exact: true }).click();
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'paused');
  const pausedAt = await dockStatus.innerText();
  await page.waitForTimeout(250);
  expect(await dockStatus.innerText()).toBe(pausedAt);
  expect(Number(pausedAt.match(/t = (\d+(?:\.\d+)?) s/)?.[1] ?? 0)).toBeGreaterThan(600);

  await page.getByRole('button', { name: '0 s', exact: true }).click();
  await expect(page.locator('h1')).toHaveText(
    'All three owners report 0 %, and no finding is open.',
  );
  await page.getByRole('button', { name: '400 s', exact: true }).click();
  await expect(page.locator('h1')).toHaveText(AT_400_HEADING);
  await page.getByRole('button', { name: '600 s', exact: true }).click();
  await expect(page.locator('h1')).toHaveText(BARRIER_HEADING);

  const mismatch = codesAtBarrier().PROGRESS_REPORTING_MISMATCH;
  const threshold = thresholdTextFor('PROGRESS_REPORTING_MISMATCH');
  const uncertainty = uncertaintyFor('PROGRESS_REPORTING_MISMATCH');
  const nextCheck = nextCheckFor('PROGRESS_REPORTING_MISMATCH');
  await expect(cell(page, mismatch, 'next')).toContainText(nextCheck);

  const openRules = page.getByRole('button', { name: 'Show rules and limits' });
  await openRules.click();
  await expect(page.getByRole('button', { name: 'Hide rules and limits' })).toBeVisible();
  const table = page.locator('table.matrix');
  await expect(table).toContainText('Which rule was met?');
  await expect(table).toContainText(threshold);
  await expect(table).toContainText(uncertainty);
  await expect(table).toContainText('Which rule was met?');
  await expect(page.locator('[data-row="rule"]')).toHaveCount(3);
  await expect(page.locator('[data-row="evidence"]')).toHaveCount(3);
  // Evidence values are the engine's compared_values, under their own labels.
  const mismatchEvidence = cell(page, mismatch, 'evidence');
  await expect(mismatchEvidence).toContainText(/Received share\s*75 %/);
  await expect(mismatchEvidence).toContainText(/Owner display\s*50 %/);
  await expect(mismatchEvidence).toContainText('Gap');
  await expect(mismatchEvidence).toContainText('25 percentage points');
  await expect(mismatchEvidence).toContainText('Throughput');
  await expect(mismatchEvidence).toContainText('10 Mbps');
  await expect(page.locator('[data-row="history"]')).toHaveCount(3);
  await expect(page.locator('[data-row="uncertainty"]')).toHaveCount(3);
  await expect(page.locator('[data-row="summary"]')).toHaveCount(3);
  await page.getByRole('button', { name: 'Hide rules and limits' }).click();
  await expect(page.locator('[data-row="rule"]')).toHaveCount(0);

  await page.getByRole('button', { name: 'End', exact: true }).click();
  await expect(page.locator('h1')).toHaveText(END_HEADING);
  await page.getByRole('button', { name: 'Replay from start' }).click();
  await expect(page.locator('h1')).toHaveText(
    'All three owners report 0 %, and no finding is open.',
  );
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'paused');
  await expect(page.getByRole('button', { name: 'Play', exact: true })).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Replay from start' })).toHaveCount(0);
});

test('playing from the barrier reaches the end in one uninterrupted run without errors', async ({
  page,
  baseURL,
}) => {
  const consoleErrors = trackConsole(page);
  const requests = trackRequests(page);
  await gotoReady(page);
  await page.getByRole('button', { name: 'Play', exact: true }).click();
  await waitForPlaying(page);
  await expect(page.locator('h1')).toHaveText(END_HEADING, { timeout: 20_000 });
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'ended');
  await expect(page.locator('.dock-state')).toContainText('Ended');
  await expect(page.locator('.dock-state')).toContainText('t = 1055 s');
  expect(requests.some((url) => url.includes('/recording/part-2.json'))).toBe(true);
  expect(consoleErrors).toEqual([]);
  const origin = new URL(baseURL ?? 'http://127.0.0.1:4173/ota-demo/').origin;
  for (const url of requests) expect(new URL(url).origin).toBe(origin);
});

test('loading is visible, and an initial load error has a working Try again', async ({ page }) => {
  let calls = 0;
  let fail = false;
  await page.route('**/recording/part-1.json', async (route) => {
    calls += 1;
    if (calls === 1) {
      await new Promise((resolve) => setTimeout(resolve, 500));
      await route.continue();
      return;
    }
    if (fail) {
      await route.fulfill({
        status: 503,
        contentType: 'text/plain',
        body: 'temporarily unavailable',
      });
    } else {
      await route.continue();
    }
  });
  const navigation = page.goto('./');
  await expect(page.locator('h1')).toHaveText('Loading the recorded comparison…');
  await navigation;
  await expect(page.locator('main[data-source-status="ready"]')).toBeVisible();

  fail = true;
  await page.reload();
  await expect(page.locator('h1')).toHaveText('The comparison could not be loaded');
  await expect(page.getByRole('button', { name: 'Try again' })).toBeVisible();
  fail = false;
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(page.locator('main[data-source-status="ready"]')).toBeVisible();
  await expect(page.locator('h1')).toHaveText(BARRIER_HEADING);
});

test('exact clock ticks on the barrier continue playback and request part 2', async ({ page }) => {
  const scenarios = [
    { from: 0, speed: 60, advance: 10_000 },
    { from: 0, speed: 30, advance: 20_000 },
    { from: 400, speed: 10, advance: 20_000 },
  ];
  const context = page.context();
  for (const scenario of scenarios) {
    const clockPage = await context.newPage();
    try {
      await clockPage.clock.install({ time: new Date('2026-01-01T00:00:00Z') });
      const requests = trackRequests(clockPage);
      await gotoReady(clockPage);
      await clockPage
        .getByRole('button', {
          name: scenario.from === 0 ? '0 s' : '400 s',
          exact: true,
        })
        .click();
      await clockPage.getByRole('button', { name: `${scenario.speed}x`, exact: true }).click();
      // An installed clock runs on by itself. Hold it: from here only runFor moves the time.
      await clockPage.clock.pauseAt(new Date('2026-01-01T01:00:00Z'));
      await clockPage.getByRole('button', { name: 'Play', exact: true }).click();
      await waitForPlaying(clockPage);
      await clockPage.clock.runFor(scenario.advance);
      await expect(clockPage.locator('main[data-playback="playing"]')).toBeVisible();
      await expect(clockPage.locator('.dock-state')).toContainText('t = 600 s');
      expect(requests.some((url) => url.includes('/recording/part-2.json'))).toBe(true);
      await clockPage.clock.runFor(1_000);
      await expect(clockPage.locator('.dock-state')).toContainText(`t = ${600 + scenario.speed} s`);
    } finally {
      await clockPage.close();
    }
  }
});

async function contrastOf(locator: Locator): Promise<number> {
  return locator.evaluate((element) => {
    const parse = (value: string): [number, number, number, number] | null => {
      const match = value.match(/rgba?\(([^)]+)\)/);
      if (!match) return null;
      const parts = match[1]
        .split(/[ ,/]+/)
        .filter(Boolean)
        .map(Number);
      return [parts[0], parts[1], parts[2], parts.length > 3 ? parts[3] : 1];
    };
    type RGBA = [number, number, number, number];
    const over = (top: RGBA, bottom: RGBA): RGBA => {
      const alpha = top[3] + bottom[3] * (1 - top[3]);
      if (alpha === 0) return [0, 0, 0, 0];
      return [
        (top[0] * top[3] + bottom[0] * bottom[3] * (1 - top[3])) / alpha,
        (top[1] * top[3] + bottom[1] * bottom[3] * (1 - top[3])) / alpha,
        (top[2] * top[3] + bottom[2] * bottom[3] * (1 - top[3])) / alpha,
        alpha,
      ];
    };
    const chain: Element[] = [];
    for (let node: Element | null = element; node; node = node.parentElement) chain.push(node);
    chain.reverse();
    let background: RGBA = [0, 0, 0, 0];
    for (const node of chain) {
      const layer = parse(getComputedStyle(node).backgroundColor);
      if (layer) background = over(layer, background);
    }
    const foreground = parse(getComputedStyle(element).color);
    if (!foreground) return 0;
    const final = over(foreground, background);
    const channel = (value: number) => {
      const normalized = value / 255;
      return normalized <= 0.04045
        ? normalized / 12.92
        : Math.pow((normalized + 0.055) / 1.055, 2.4);
    };
    const luminance = (color: RGBA) =>
      0.2126 * channel(color[0]) + 0.7152 * channel(color[1]) + 0.0722 * channel(color[2]);
    const light = Math.max(luminance(final), luminance(background));
    const dark = Math.min(luminance(final), luminance(background));
    return (light + 0.05) / (dark + 0.05);
  });
}

/** The pointer is off every button, and each change of colour has come to its end. */
async function pointerAway(page: Page): Promise<void> {
  await page.mouse.move(0, 0);
  await expect(page.locator('button:hover')).toHaveCount(0);
  await coloursAtRest(page);
}

/** Asking for the transitions also starts those that the last change of state calls for. */
async function coloursAtRest(page: Page): Promise<void> {
  await page.evaluate(() =>
    Promise.all(document.getAnimations().map((one) => one.finished.catch(() => undefined))),
  );
}

test('the replay sentence and Recorded replay mark remain in view at the bottom', async ({
  page,
}) => {
  for (const viewport of [
    { width: 1440, height: 900 },
    { width: 390, height: 844 },
  ]) {
    await page.setViewportSize(viewport);
    await gotoReady(page);
    const sentence = page.locator('.data-notice');
    const mark = page.locator('.recorded-mark');
    await expect(sentence).toHaveText(
      'Interactive replay of recorded diagnostic engine output using synthetic vehicle data.',
    );
    await expect(sentence).toBeInViewport();
    await expect(mark).toBeInViewport();
    await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
    await expect(sentence).toBeInViewport();
    await expect(mark).toBeInViewport();
  }
});

test('every enabled control keeps 4.5 contrast in every state', async ({ page }) => {
  await gotoReady(page);
  await page.getByRole('button', { name: '400 s', exact: true }).click();
  await page.getByRole('button', { name: '10x', exact: true }).click();
  await pointerAway(page);
  const buttons = page.locator('button:not(:disabled)');
  const count = await buttons.count();
  expect(count).toBeGreaterThan(8);
  for (let index = 0; index < count; index += 1) {
    const button = buttons.nth(index);
    const name =
      (await button.getAttribute('aria-label')) ??
      (await button.innerText()).replace(/\s+/g, ' ').trim();
    await pointerAway(page);
    expect(await contrastOf(button), `normal ${name}`).toBeGreaterThanOrEqual(4.5);
    await button.hover();
    await coloursAtRest(page);
    expect(await contrastOf(button), `hover ${name}`).toBeGreaterThanOrEqual(4.5);
    await pointerAway(page);
    await button.focus();
    await coloursAtRest(page);
    expect(await contrastOf(button), `focus ${name}`).toBeGreaterThanOrEqual(4.5);
  }
  const pressed = page.locator('button[aria-pressed="true"]:not(:disabled)');
  expect(await pressed.count()).toBeGreaterThanOrEqual(2);
  for (let index = 0; index < (await pressed.count()); index += 1) {
    const button = pressed.nth(index);
    const name = (await button.innerText()).trim();
    await pointerAway(page);
    expect(await contrastOf(button), `pressed ${name}`).toBeGreaterThanOrEqual(4.5);
    await button.hover();
    await coloursAtRest(page);
    expect(await contrastOf(button), `pressed+hover ${name}`).toBeGreaterThanOrEqual(4.5);
    await pointerAway(page);
    await button.focus();
    await coloursAtRest(page);
    expect(await contrastOf(button), `pressed+focus ${name}`).toBeGreaterThanOrEqual(4.5);
  }
});

test('the page is dark whatever the system setting is and has no theme switch', async ({
  page,
}) => {
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme });
    await gotoReady(page);
    await expect(page.locator('body')).toHaveCSS('background-color', 'rgb(13, 18, 20)');
    await expect(page.locator('html')).toHaveCSS('color-scheme', 'dark');
    await expect(page.getByRole('button', { name: /theme/i })).toHaveCount(0);
  }
});

test('a failed second part keeps the barrier table on screen and Try again recovers', async ({
  page,
}) => {
  let fail = true;
  await page.route('**/recording/part-2.json', async (route) => {
    if (fail) {
      await route.fulfill({
        status: 503,
        contentType: 'text/plain',
        body: 'temporarily unavailable',
      });
    } else {
      await route.continue();
    }
  });
  await gotoReady(page);
  const before = await page.locator('table.matrix').innerText();
  await page.getByRole('button', { name: 'End', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Try again' })).toBeVisible();
  await expect(page.locator('h1')).toHaveText(BARRIER_HEADING);
  expect(await page.locator('table.matrix').innerText()).toBe(before);
  await expect(page.locator('main')).toHaveAttribute('data-source-status', 'error');
  fail = false;
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(page.locator('h1')).toHaveText(END_HEADING);
  await expect(page.locator('main[data-source-status="ready"]')).toBeVisible();
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'ended');
});

test('keyboard alone can open rules, play, pause, change speed and seek', async ({ page }) => {
  await gotoReady(page);
  await page.keyboard.press('Tab');
  expect(await activeName(page)).toBe('Skip to the comparison');
  await page.keyboard.press('Enter');
  await expect(page.locator('#comparison')).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  expect(await activeName(page)).toBe('Skip to the comparison');
  expect(await page.locator(':focus-visible').count()).toBeGreaterThan(0);

  await page.keyboard.press('Tab');
  await tabUntil(page, /^Show rules and limits$/);
  await page.keyboard.press('Enter');
  await expect(page.locator('[data-row="rule"]').first()).toBeVisible();

  await tabUntil(page, /^Play$/);
  await page.keyboard.press('Enter');
  await waitForPlaying(page);
  await tabUntil(page, /^Pause$/);
  await page.keyboard.press('Enter');
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'paused');

  await tabUntil(page, /^30x$/);
  await page.keyboard.press('Enter');
  await expect(page.getByRole('button', { name: '30x', exact: true })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await tabUntil(page, '400 s');
  await page.keyboard.press('Enter');
  await expect(page.locator('h1')).toHaveText(AT_400_HEADING);
  await expect(page.locator('main')).toHaveAttribute('data-playback', 'paused');
});

test.describe('responsive geometry', () => {
  test.describe('desktop 1440x900', () => {
    test.use({ viewport: { width: 1440, height: 900 } });

    test('everything up to How did it get here? is visible without scrolling', async ({ page }) => {
      await gotoReady(page);
      const top = await dockTop(page);
      expect(await page.evaluate(() => window.scrollY)).toBe(0);
      const traceCells = page.locator('[data-row="trace"]');
      await expect(traceCells).toHaveCount(3);
      for (let i = 0; i < 3; i += 1) {
        const box = await traceCells.nth(i).boundingBox();
        expect(box).not.toBeNull();
        expect(box!.y + box!.height).toBeLessThanOrEqual(top);
      }
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth,
      );
      expect(overflow).toBe(false);
    });
  });

  test.describe('phone 390x844', () => {
    test.use({
      viewport: { width: 390, height: 844 },
      deviceScaleFactor: 2,
      isMobile: true,
      hasTouch: true,
    });

    test('all three vehicles show the observed rows before the dock', async ({ page }) => {
      await gotoReady(page);
      const top = await dockTop(page);
      const codes = await headerCodes(page);
      expect(codes).toHaveLength(3);
      const lefts: number[] = [];
      for (const code of codes) {
        for (const row of ['owner', 'received', 'moving', 'age', 'last']) {
          const box = await cell(page, code, row).boundingBox();
          expect(box, `${code} ${row}`).not.toBeNull();
          expect(box!.y).toBeGreaterThanOrEqual(0);
          expect(box!.y + box!.height).toBeLessThanOrEqual(top + 0.5);
          expect(box!.x + box!.width).toBeLessThanOrEqual(390.5);
          if (row === 'owner') lefts.push(box!.x);
        }
      }
      expect([...lefts].sort((a, b) => a - b)).toEqual(lefts);
      expect(new Set(lefts).size).toBe(3);
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth,
      );
      expect(overflow).toBe(false);
      expect(await page.evaluate(() => window.scrollY)).toBe(0);
    });

    test('open rules and limits stay inside the screen, and a value is not one letter wide', async ({
      page,
    }) => {
      await gotoReady(page);
      await page.getByRole('button', { name: 'Show rules and limits' }).click();
      await expect(page.locator('.evidence-list').first()).toBeVisible();
      // a phone, the first width of the wide table, a tablet, and the first width side by side
      for (const width of [390, 761, 820, 1023, 1024]) {
        await page.setViewportSize({ width, height: 844 });
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
        const widths = await page
          .locator('.evidence-list dd')
          .evaluateAll((values) => values.map((value) => value.getBoundingClientRect().width));
        expect(widths.length).toBeGreaterThan(10);
        expect(Math.min(...widths), `at ${width}`).toBeGreaterThan(60);
      }
    });
  });
});
