import { execFileSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import type { Page } from '@playwright/test';
import { API, LIVE } from './live';

const post = async (path: string, body?: unknown): Promise<{ id: string }> => {
  const answer = await fetch(`${API}${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!answer.ok) throw new Error(`${path}: ${answer.status} ${await answer.text()}`);
  return (await answer.json()) as { id: string };
};
let made = 0;

/** Changes something in the database of this test, as its owner. */
export function changeStored(sql: string): void {
  const url = process.env.OTA_MIGRATION_DATABASE_URL!.replace('+asyncpg', '');
  execFileSync('psql', [url, '-XAtq', '-v', 'ON_ERROR_STOP=1', '-c', sql]);
}

/** Takes the database away from the backend, or gives it back; the server itself stays. */
export function databaseIsThere(there: boolean): void {
  const url = process.env.OTA_BOOTSTRAP_DATABASE_URL!.replace('+asyncpg', '');
  const name = new URL(process.env.OTA_MIGRATION_DATABASE_URL!).pathname.slice(1);
  const run = (sql: string) =>
    execFileSync('psql', [url, '-XAtq', '-v', 'ON_ERROR_STOP=1', '-c', sql]);
  run(`ALTER DATABASE "${name}" WITH ALLOW_CONNECTIONS ${there}`);
  if (!there)
    run(`SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${name}'`);
}

/** Changes what the simulation of a session does. */
function configure(id: string, change: Record<string, unknown>): void {
  const sql = `UPDATE private.simulation_configs SET config = config || '${JSON.stringify(change)}'::jsonb WHERE session_id = '${id}'`;
  changeStored(sql);
}

/** A vehicle code that says nothing: ten random characters, the same kind for every scenario. */
export const neutralCode = (): string =>
  `SYN-${[...randomBytes(10)].map((one) => '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'[one % 36]).join('')}`;

/** A session of its own, made and started through the API and not by a page. */
export async function newSession(
  scenario: string,
  speed: number | 'instant',
  change?: Record<string, unknown>,
  code?: string,
): Promise<string> {
  const listed = (await (await fetch(`${API}/scenarios?limit=50`)).json()) as {
    items: { id: string; slug: string }[];
  };
  made += 1;
  const vehicle = await post('/vehicles', {
    synthetic_code: code ?? `SYN-ONE-${Date.now().toString(36)}-${made}`,
    profile: 'synthetic-sedan-lr-v1',
    last_confirmed_version: 'SYN-1.4.0',
  });
  const session = await post('/sessions', {
    vehicle_id: vehicle.id,
    scenario_id: listed.items.find((one) => one.slug === scenario)!.id,
    target_version: 'SYN-1.5.0',
    seed: 42,
    speed,
  });
  if (change !== undefined) configure(session.id, change);
  await post(`/sessions/${session.id}/start`);
  return session.id;
}

export const vehicleUrl = (id: string): string => `${LIVE}?session=${id}`;

/** The requests to the backend, without the numbers in them. */
export function requestsOf(page: Page): string[] {
  const log: string[] = [];
  page.on('request', (r) => {
    const { pathname } = new URL(r.url());
    if (pathname.startsWith('/api/')) log.push(`${r.method()} ${pathname.split('/').at(-1)}`);
  });
  return log;
}

export const fact = (page: Page, name: string) => page.locator(`[data-fact="${name}"]`);

/** The five values under the cursor, and the second they belong to. */
export const readout = (page: Page) =>
  page.evaluate(() => {
    const at = document.querySelector('.readout b')!.textContent!;
    const values = [...document.querySelectorAll<HTMLElement>('.readout [data-value]')].map(
      (one) => [one.dataset.value!, one.querySelector('dd')!.textContent!] as const,
    );
    const note = document.querySelector('.readout .sub')!.textContent!;
    return { at, note, values: Object.fromEntries(values) as Record<string, string> };
  });

/** What is drawn: the places of each curve, counted in the page itself. */
export const drawn = (page: Page) =>
  page.evaluate(() => {
    const curves: Record<string, number> = {};
    for (const curve of document.querySelectorAll<HTMLElement>('[data-curve]'))
      curves[curve.dataset.curve!] =
        curve.querySelectorAll('circle').length +
        [...curve.querySelectorAll('polyline')].reduce(
          (sum, line) => sum + line.getAttribute('points')!.split(' ').length,
          0,
        );
    return {
      curves,
      marks: [...document.querySelectorAll('[data-chart]')].map((chart) =>
        [...chart.querySelectorAll<HTMLElement>('[data-mark]')].map((m) => Number(m.dataset.mark)),
      ),
      lines: document.querySelectorAll('.log tbody tr').length,
    };
  });

/** One statement about a value: known now, or what it was and when. */
type Value = { known: boolean; value: string; at: string | null };
export interface Said {
  displayed: Value;
  received: Value;
  /** Null after the final report: the comparison then says "Update ended" instead. */
  throughput: Value | null;
  stage: Value;
  age: string;
  assessment: string | null;
  conclusion: string;
  checks: string[];
  notKnown: string;
  next: string;
  findings: { code: string; rule: string; history: string[] }[];
  policy: string;
}
const plain = (text: string): string => text.replace(/\s+/g, ' ').trim();
/** Words of the server for a reason, written in one way. */
const reason = (text: string): string =>
  plain(text).replace(/(?: — |: )(.+)$/, (_, words: string) => {
    const same = words.toLowerCase().replaceAll('_', ' ');
    return ` (${same})`;
  });
function valueOf(value: string, note: string): Value {
  if (value !== 'Unknown now') return { known: true, value, at: null };
  const was = /^was (.+?)(?:, [\d,.]+ MB)? at (t = -?[\d.]+ s)/.exec(note);
  return { known: false, value: was?.[1] ?? '', at: was?.[2] ?? null };
}

/** Everything that the comparison says about one vehicle. */
export async function saidByComparison(page: Page, code: string): Promise<Said> {
  const rules = page.getByRole('button', { name: 'Show rules and limits' });
  if ((await rules.count()) > 0) await rules.click();
  const raw = await page.evaluate((vehicle) => {
    const cell = (row: string) =>
      document.querySelector<HTMLElement>(`td[data-row="${row}"][data-vehicle="${vehicle}"]`)!;
    const text = (one: Element | null | undefined) => (one as HTMLElement | null)?.innerText ?? '';
    const pair = (row: string) => [
      text(cell(row).querySelector('.val')),
      text(cell(row).querySelector('small')),
    ];
    const all = (row: string, what: string) =>
      [...cell(row).querySelectorAll<HTMLElement>('.detail-finding')].map((one) => ({
        code: one.dataset.finding!,
        lines: [...one.querySelectorAll(what)].map(text),
      }));
    return {
      owner: pair('owner'),
      received: pair('received'),
      moving: pair('moving'),
      last: pair('last'),
      age: pair('age')[0],
      assessment: cell('conclusion').dataset.assessment ?? null,
      conclusion: text(cell('conclusion').querySelector('.conclusion')),
      checks: [...cell('checks').querySelectorAll('.check')].map(text),
      notKnown: text(cell('checks').querySelector(':scope > p')),
      next: text(cell('next')),
      rules: all('rule', 'p'),
      history: all('history', 'li'),
      policy: text(document.querySelector('.provenance')),
    };
  }, code);
  return {
    displayed: valueOf(raw.owner[0], raw.owner[1]),
    received: valueOf(raw.received[0], raw.received[1]),
    throughput: raw.moving[0] === 'Update ended' ? null : valueOf(raw.moving[0], raw.moving[1]),
    stage: valueOf(raw.last[0], raw.last[1]),
    age: raw.age,
    assessment: raw.assessment,
    conclusion: plain(raw.conclusion),
    checks: raw.checks.map(plain),
    notKnown: plain(raw.notKnown),
    next: plain(raw.next),
    findings: raw.rules.map(({ code: name, lines }, index) => ({
      code: name,
      rule: plain(lines[0]),
      history: raw.history[index].lines.map(reason),
    })),
    policy: /Policy (\S+) · ([0-9a-f]{64})/.exec(raw.policy)!.slice(1).join(' '),
  };
}

/** The same from the page of that vehicle, read from the places where this page has it. */
export async function saidByVehicle(page: Page): Promise<Said> {
  for (const toggle of await page.locator('.finding-toggle[aria-expanded="false"]').all())
    await toggle.click();
  const raw = await page.evaluate(() => {
    const text = (one: Element | null | undefined) => (one as HTMLElement | null)?.innerText ?? '';
    const pair = (name: string) => {
      const one = document.querySelector(`[data-fact="${name}"]`)!;
      return [text(one.querySelector('.fact-value')), text(one.querySelector('small'))];
    };
    const assessment = document.querySelector<HTMLElement>('.assessment-state')!.dataset;
    return {
      displayed: pair('displayed'),
      received: pair('received'),
      throughput: pair('throughput'),
      stage: pair('stage'),
      age: pair('age')[0],
      assessment: assessment.assessment === 'NONE' ? null : assessment.assessment!,
      conclusion: text(document.querySelector('.panel-assessment .conclusion')),
      checks: [...document.querySelectorAll('.panel-assessment .check')].map(text),
      notKnown: text(document.querySelector('[data-not-known]')),
      next: text(document.querySelector('[data-next-check]')),
      findings: [...document.querySelectorAll<HTMLElement>('.finding')].map((one) => ({
        code: one.dataset.finding!,
        rule: text(one.querySelector('[data-line="threshold"] dd')),
        history: [...one.querySelectorAll('.finding-history > li > p')].map(text),
      })),
      policy: ['version', 'hash'].map((name) =>
        text(document.querySelector(`[data-policy="${name}"]`)),
      ),
    };
  });
  return {
    displayed: valueOf(raw.displayed[0], raw.displayed[1]),
    received: valueOf(raw.received[0], raw.received[1]),
    throughput: raw.age === 'Final report' ? null : valueOf(raw.throughput[0], raw.throughput[1]),
    stage: valueOf(raw.stage[0], raw.stage[1]),
    age: raw.age,
    assessment: raw.assessment,
    conclusion: plain(raw.conclusion),
    checks: raw.checks.map(plain),
    notKnown: plain(raw.notKnown),
    next: plain(raw.next),
    findings: raw.findings.map((one) => ({
      code: one.code,
      rule: plain(one.rule),
      history: one.history.map(reason),
    })),
    policy: raw.policy.join(' '),
  };
}

/** Megabytes in use: by the page after its rubbish was collected, and by the backend. */
export async function memoryOf(page: Page): Promise<{ page: number; backend: number }> {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('HeapProfiler.collectGarbage');
  const { usedSize } = await cdp.send('Runtime.getHeapUsage');
  await cdp.detach();
  const list = execFileSync('ps', ['-Ao', 'rss=,command='], { encoding: 'utf8' }).split('\n');
  const own = list.filter((line) => line.includes(`--port ${new URL(API).port}`));
  const kilobytes = Math.max(...own.map((line) => Number(line.trim().split(/\s+/)[0])));
  return { page: usedSize / 1e6, backend: kilobytes / 1e3 };
}

/** The owner of the simulations: another number means that somebody took them over. */
export function ownerEpoch(): string {
  const url = process.env.OTA_MIGRATION_DATABASE_URL!.replace('+asyncpg', '');
  const sql = 'SELECT epoch FROM runner.runner_ownership';
  return execFileSync('psql', [url, '-XAtq', '-c', sql], { encoding: 'utf8' }).trim();
}

/** Before the page: its streams can then be broken as if the connection had gone. */
export const letStreamsBeCut = (page: Page): Promise<unknown> =>
  page.addInitScript(() => {
    const cuts = new Set<AbortController>();
    const real = window.fetch.bind(window);
    window.fetch = (input, init) => {
      if (!String(input).includes('/stream?')) return real(input, init);
      const cut = new AbortController();
      cuts.add(cut);
      return real(input, { ...init, signal: AbortSignal.any([init!.signal!, cut.signal]) });
    };
    Object.assign(window, { cutStreams: () => cuts.forEach((cut) => cut.abort()) });
  });
export const cutStreams = (page: Page): Promise<void> =>
  page.evaluate(() => (window as unknown as { cutStreams: () => void }).cutStreams());
