import { execFileSync } from 'node:child_process';
import { chromium, type Browser, type Page } from '@playwright/test';
import { API, LIVE } from './live';
import { watched, type Watched } from './requests';
import { neutralCode } from './vehicle';

export const at = (path: string): string => new URL(path, LIVE).href;
export const TOKEN = process.env.OTA_EVALUATOR_TOKEN!;

/** One question to the database of this test, one line for each row. */
export const sql = (query: string): string[] =>
  execFileSync(
    'psql',
    [
      process.env.OTA_MIGRATION_DATABASE_URL!.replace('+asyncpg', ''),
      '-XAtq',
      '-v',
      'ON_ERROR_STOP=1',
      '-c',
      query,
    ],
    { encoding: 'utf8' },
  )
    .split('\n')
    .filter((line) => line !== '');

/** Everything that is stored: a fingerprint of each table that a request could change. */
export const stored = (): string[] =>
  [
    'observed.vehicles',
    'runner.update_sessions',
    'runner.runner_states',
    'runner.session_events',
    'private.simulation_configs',
    'private.session_truth',
    'observed.telemetry_samples',
  ].map(
    (table) =>
      `${table} ${sql(`SELECT count(*) || ' ' || coalesce(md5(string_agg(t::text, '|' ORDER BY t::text)), '') FROM ${table} t`)[0]}`,
  );

/** The sessions of one vehicle code, as `ID state`, oldest first. */
export const sessionsOfCode = (code: string): string[] =>
  sql(
    `SELECT s.id || ' ' || r.runner_state FROM runner.update_sessions s JOIN observed.vehicles v ON v.id = s.vehicle_id JOIN runner.runner_states r ON r.session_id = s.id WHERE v.synthetic_code = '${code}' ORDER BY s.created_at`,
  );

export const scenarioOf = (id: string): string =>
  sql(
    `SELECT p.slug || ' ' || c.seed FROM private.simulation_configs c JOIN private.scenario_presets p ON p.id = c.scenario_preset_id WHERE c.session_id = '${id}'`,
  )[0];

/**
 * A browser that keeps a page it has left and shows it again as it was.  Playwright switches
 * that off, and the small Chromium without a window does not have it at all.
 */
export const rememberingBrowser = (): Promise<Browser> =>
  chromium.launch({
    channel: 'chromium',
    ignoreDefaultArgs: ['--disable-back-forward-cache'],
  });
/** Call it on the page that will be left; `wasKept` then says whether it came back as it was. */
export const watchReturn = (page: Page): Promise<void> =>
  page.evaluate(() =>
    window.addEventListener('pageshow', (event) =>
      Object.assign(window, { wasKept: event.persisted }),
    ),
  );
/** Not `page.goBack()`: that waits for a page to load, and a kept one does not load. */
export async function backToKept(page: Page): Promise<void> {
  await page.evaluate(() => setTimeout(() => history.back()));
  await page.waitForFunction(() => (window as { wasKept?: boolean }).wasKept === true);
}

export const command = async (id: string, name: string): Promise<number> =>
  (await fetch(`${API}/sessions/${id}/${name}`, { method: 'POST' })).status;

/** A page of the lab in a window whose requests are all written down. */
export async function openLab(
  browser: Browser,
  search = '',
  width = 1440,
): Promise<Watched & { page: Page }> {
  const window = await watched(browser, { viewport: { width, height: 900 } });
  const page = await window.context.newPage();
  await page.goto(at(`/lab.html${search}`));
  return { ...window, page };
}

export const launchAddress = (code = neutralCode()): { code: string; url: string } => ({
  code,
  url: at(`/lab.html?launch=${code}`),
});

/** The commands that went to the server, as `POST vehicles`. */
export const sentBy = (window: Watched): string[] =>
  window
    .asked()
    .filter(({ method }) => method !== 'GET')
    .map(({ method, url }) => `${method} ${new URL(url).pathname.split('/').at(-1)}`);
