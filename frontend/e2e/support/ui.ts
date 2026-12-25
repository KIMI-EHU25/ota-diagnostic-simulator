import { readFileSync } from 'node:fs';
import { expect, type Locator, type Page } from '@playwright/test';

export const part1 = JSON.parse(
  readFileSync(new URL('../../public/recording/part-1.json', import.meta.url), 'utf8'),
);
export const part2 = JSON.parse(
  readFileSync(new URL('../../public/recording/part-2.json', import.meta.url), 'utf8'),
);

export const CODE_BY_TITLE: Record<string, string> = {
  'Display behind the download': 'PROGRESS_REPORTING_MISMATCH',
  'Download stalled': 'DOWNLOAD_STALLED',
  'Present state unknown': 'TELEMETRY_STALE',
};

export const TITLE_BY_CODE: Record<string, string> = {
  DOWNLOAD_STALLED: 'Download stalled',
  PROGRESS_REPORTING_MISMATCH: 'Display behind the download',
  TELEMETRY_STALE: 'Present state unknown',
};

export function codesAtBarrier(): Record<string, string> {
  const step = part1.steps.find((entry: { t: number }) => entry.t === 600);
  const byCode: Record<string, string> = {};
  step.results.forEach((result: { findings: Array<{ finding: number }> }, index: number) => {
    const first = result.findings[0];
    if (!first) return;
    const catalog = part1.findings[first.finding];
    byCode[catalog.code] = part1.vehicles[index].synthetic_code;
  });
  return byCode;
}

export function endOutcomes(): Record<string, string> {
  return part2.end.observed_outcome;
}

export function endTitle(outcome: string): string {
  if (outcome === 'FAILED') return 'Failed, confirmed';
  if (outcome === 'COMPLETED') return 'Completed, confirmed';
  if (outcome === 'UNCONFIRMED') return 'The simulation ended. No final report was received.';
  return outcome;
}

export function thresholdTextFor(code: string): string {
  const finding = part1.findings.find((entry: { code: string }) => entry.code === code);
  return part1.texts[finding.threshold];
}

export function nextCheckFor(code: string): string {
  const finding = part1.findings.find((entry: { code: string }) => entry.code === code);
  return part1.texts[finding.suggested_next_check];
}

export function uncertaintyFor(code: string): string {
  const finding = part1.findings.find((entry: { code: string }) => entry.code === code);
  return part1.texts[finding.uncertainty];
}

export async function gotoReady(page: Page): Promise<void> {
  await page.goto('./');
  await expect(page.locator('main[data-source-status="ready"]')).toBeVisible();
}

export function cell(page: Page, code: string, row: string): Locator {
  return page.locator(`[data-row="${row}"][data-vehicle="${code}"]`);
}

export async function heading(page: Page): Promise<string> {
  return (await page.locator('h1').innerText()).trim();
}

export async function conclusions(page: Page): Promise<Record<string, string>> {
  const codes = await page
    .locator('thead th.vehicle-head[data-vehicle]')
    .evaluateAll((elements) => elements.map((element) => element.getAttribute('data-vehicle')!));
  const result: Record<string, string> = {};
  for (const code of codes) {
    result[code] = (
      await cell(page, code, 'conclusion').locator('.conclusion-title > span').last().innerText()
    ).trim();
  }
  return result;
}

export async function headerCodes(page: Page): Promise<string[]> {
  return page
    .locator('thead th.vehicle-head[data-vehicle]')
    .evaluateAll((elements) => elements.map((element) => element.getAttribute('data-vehicle')!));
}

export async function columnSnapshot(page: Page, code: string): Promise<Record<string, string>> {
  const rows = [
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
  ];
  const snapshot: Record<string, string> = {};
  for (const row of rows) {
    snapshot[row] = (await cell(page, code, row).innerText()).replace(/\s+/g, ' ').trim();
  }
  return snapshot;
}

export async function dockTop(page: Page): Promise<number> {
  const box = await page.locator('footer.dock').boundingBox();
  if (!box) throw new Error('the dock is not visible');
  return box.y;
}

export async function waitForPlaying(page: Page): Promise<void> {
  await expect(page.locator('main[data-playback="playing"]')).toBeVisible();
}

export async function activeName(page: Page): Promise<string> {
  return page.evaluate(() => {
    const active = document.activeElement;
    if (!(active instanceof HTMLElement)) return '';
    return active.getAttribute('aria-label') ?? active.textContent?.trim() ?? '';
  });
}

/** Keyboard-only navigation until the focused control matches the requested name. */
export async function tabUntil(page: Page, name: RegExp | string, limit = 30): Promise<void> {
  const wanted = typeof name === 'string' ? new RegExp(`^${name}$`) : name;
  for (let i = 0; i < limit; i += 1) {
    await page.keyboard.press('Tab');
    if (wanted.test(await activeName(page))) return;
  }
  throw new Error(`could not reach keyboard control ${name}`);
}

export function trackConsole(page: Page): string[] {
  const errors: string[] = [];
  page.on('console', (message) => {
    if (message.type() === 'error') errors.push(message.text());
  });
  page.on('pageerror', (error) => errors.push(error.message));
  return errors;
}

export function trackRequests(page: Page): string[] {
  const requests: string[] = [];
  page.on('request', (request) => requests.push(request.url()));
  return requests;
}
