import fs from 'node:fs';
import path from 'node:path';
import { request, type Page } from '@playwright/test';

export const LIVE = process.env.LIVE_URL!;
export const API = process.env.API_URL!;
const FLAGS = process.env.FLAGS!;
/**
 * How long a test waits for virtual time to pass: to the stop, to the three ends.  A slow
 * computer does not reach the chosen speed.  This only waits for a state; how fast the page
 * has to answer stands in the tests with a number of its own.
 */
export const VIRTUAL_TIME = 60_000;
export const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** Ends what a test left running, except these sessions. */
export async function cancelAll(except: readonly string[] = []): Promise<void> {
  const ctx = await request.newContext({ baseURL: API });
  try {
    for (let attempt = 0; attempt < 20; attempt += 1) {
      const listed = await (await ctx.get(`${API}/sessions?limit=200`)).json();
      const active = (listed.items ?? []).filter(
        (item: { id: string; runner_state: string }) =>
          !['FINISHED', 'CANCELLED'].includes(item.runner_state) && !except.includes(item.id),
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

export const runIds = (page: Page) => new URL(page.url()).searchParams.get('run')?.split(',') ?? [];

export async function contrastViolations(
  page: Page,
): Promise<{ count: number; violations: string[] }> {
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

export async function openLive(page: Page, url = LIVE): Promise<void> {
  await page.goto(url);
}

export async function startRun(page: Page): Promise<string[]> {
  await page.getByRole('button', { name: 'Compare 50% Conditions' }).click();
  await page.waitForURL(/\?run=/);
  await page.waitForSelector('text=What does the owner see?');
  return runIds(page);
}

/** The script beside the suite kills and starts the backend when it sees these files. */
const flag = (name: string) => path.join(FLAGS, name);
async function ask(name: string, done: string): Promise<void> {
  fs.writeFileSync(flag(name), '');
  while (!fs.existsSync(flag(done))) await sleep(40);
}
export async function killBackend(): Promise<void> {
  for (const name of ['kill', 'up', 'down', 'ready']) fs.rmSync(flag(name), { force: true });
  await ask('kill', 'down');
}
/** Starts it with these settings beside the usual ones; without any it has the usual ones again. */
export const startBackend = (settings: Record<string, string> = {}): Promise<void> => {
  const lines = Object.entries(settings).map(([name, value]) => `${name}='${value}'`);
  fs.writeFileSync(flag('env'), lines.join('\n'));
  return ask('up', 'ready');
};

/** The sessions as the backend has them now, without the page. */
export const sessionsOf = (
  ids: readonly string[],
): Promise<{ sim_ms: number; runner_state: string }[]> =>
  Promise.all(ids.map(async (id) => (await fetch(`${API}/sessions/${id}`)).json()));

/** What the backend stored for one session: the events, and the reports of the download. */
export interface Stored {
  code: string;
  events: { event_id: number; sample: { source_sim_ms: number } | null }[];
  /** Seconds since the download began. */
  reports: number[];
}
export async function storedOf(id: string): Promise<Stored> {
  const get = async (what: string) => (await fetch(`${API}/sessions/${id}/${what}`)).json();
  const { session, evidence } = await get('diagnostics');
  const events: Stored['events'] = [];
  for (;;) {
    const page = await get(`events?limit=200&after_event_id=${events.length}`);
    events.push(...page.items);
    if (page.items.length === 0 || events.length >= page.up_to_event_id) break;
  }
  const reports = events
    .filter((event) => event.sample !== null)
    .map((event) => (event.sample!.source_sim_ms - evidence.download_started_sim_ms) / 1000)
    .filter((seconds) => seconds >= 0);
  return { code: session.synthetic_code, events, reports };
}

/** Runs in the page: where each chart has its reports, from 0 at the start to 1 at the last. */
export function chartPlaces(): Record<string, number[]> {
  const places: Record<string, number[]> = {};
  for (const cell of document.querySelectorAll<HTMLElement>('td[data-row="trace"]')) {
    const xs: number[] = [];
    for (const shape of cell.querySelectorAll('g > polyline[stroke="var(--received)"], g > circle'))
      if (shape.tagName === 'circle') xs.push(Number(shape.getAttribute('cx')));
      else
        for (const point of shape.getAttribute('points')!.split(' '))
          xs.push(Number(point.split(',')[0]));
    places[cell.dataset.vehicle!] = xs.map((x) => (x - 30) / (xs[xs.length - 1] - 30));
  }
  return places;
}
/** The reports in the charts, in seconds, so that they can be compared with the stored ones. */
export function chartReports(
  places: Record<string, number[]>,
  { code, reports }: Stored,
): number[] {
  return (places[code] ?? []).map((place) => Math.round(place * reports[reports.length - 1]));
}

/** What a saved report says, as far as the tests read it. */
export interface SavedReport {
  session: { id: string; synthetic_code: string; observed_outcome: string; runner_state: string };
  cutoff_sim_ms: number;
  evidence: { download_started_sim_ms: number };
  at_barrier: { barrier_sim_ms: number; report_age_ms: number } | null;
  findings: { code: string; evidence_history: { phase: string; sim_ms: number }[] }[];
  timeline: { event_id: number; sim_ms: number; kind: string }[];
  samples: { failure_code: string | null }[];
}

/** Press the button of one vehicle and read the file that the browser saved. */
export async function saveReport(
  page: Page,
  code: string,
  format: 'HTML' | 'JSON',
): Promise<{ name: string; text: string }> {
  const [download] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: `${format} report of ${code}`, exact: true }).click(),
  ]);
  return {
    name: download.suggestedFilename(),
    text: fs.readFileSync(await download.path(), 'utf8'),
  };
}

export async function saveAll(page: Page): Promise<{ name: string; report: SavedReport }[]> {
  const heads = page.locator('th.vehicle-head');
  const codes = await heads.evaluateAll((all) =>
    all.map((h) => (h as HTMLElement).dataset.vehicle!),
  );
  const saved = [];
  for (const code of codes) {
    const { name, text } = await saveReport(page, code, 'JSON');
    saved.push({ name, report: JSON.parse(text).content as SavedReport });
  }
  return saved;
}

/** Outcome and findings of a report, with the seconds since the download began. */
export function story(report: SavedReport): Record<string, unknown> {
  const t = (simMs: number) => (simMs - report.evidence.download_started_sim_ms) / 1000;
  return {
    outcome: report.session.observed_outcome,
    until: t(report.cutoff_sim_ms),
    failure: report.samples.map((sample) => sample.failure_code).find((code) => code !== null),
    findings: report.findings.flatMap(({ code, evidence_history }) =>
      evidence_history.map(({ phase, sim_ms }) => `${code} ${phase} ${t(sim_ms)}`),
    ),
    timeline: report.timeline
      .filter(({ kind }) => kind.startsWith('FINDING_'))
      .map(({ kind, sim_ms }) => `${kind} ${t(sim_ms)}`),
  };
}

/** The end of the three vehicles, always the same: with a restart on the way and without. */
export const ENDS = [
  {
    outcome: 'COMPLETED',
    until: 1055,
    failure: undefined,
    findings: [
      'PROGRESS_REPORTING_MISMATCH FINDING_OPENED 515',
      'PROGRESS_REPORTING_MISMATCH FINDING_RECOVERED 695',
    ],
    timeline: ['FINDING_OPENED 515', 'FINDING_RECOVERED 695'],
  },
  {
    outcome: 'FAILED',
    until: 700,
    failure: 'TRANSFER_TIMEOUT',
    findings: [
      'DOWNLOAD_STALLED FINDING_OPENED 520',
      'DOWNLOAD_STALLED FINDING_ENDED_UNRESOLVED 700',
    ],
    timeline: ['FINDING_OPENED 520', 'FINDING_ENDED_UNRESOLVED 700'],
  },
  {
    outcome: 'UNCONFIRMED',
    until: 1055,
    failure: undefined,
    findings: ['TELEMETRY_STALE FINDING_OPENED 415'],
    timeline: ['FINDING_OPENED 415'],
  },
];
export const byOutcome = (reports: readonly { report: SavedReport }[]) =>
  reports
    .map(({ report }) => story(report))
    .sort((a, b) => String(a.outcome).localeCompare(String(b.outcome)));
