import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import type { Reading, ReadingState } from '@/source/live';
import { ticks } from '@/source/live';
import { readOverview } from '@/source/live/overview';
import { readSessionRow } from '@/source/live/sessions';
import { ageWords } from '@/components/ReadingNote';
import { OverviewPage, neutralCode } from '@/pages/OverviewPage';
import { HistoryPage } from '@/pages/HistoryPage';
import { ID, overview, session } from './support/sessions';

const text = (html: string) =>
  html
    .replace(/<[^>]+>/g, ' ')
    .replace(/&#x27;/g, "'")
    .replace(/\s+/g, ' ')
    .trim();

function reading<T>(state: Partial<ReadingState<T>>): Reading<T> {
  const readAt = state.data ? { clock: Date.now(), ticks: ticks() } : null;
  const full = { data: null, readAt, problem: null, busy: false, ...state };
  return {
    getState: () => full,
    subscribe: () => () => undefined,
    read: () => Promise.resolve(),
    dispose: () => undefined,
  };
}
type State = Parameters<typeof reading>[0];
const page = (state: State) =>
  renderToStaticMarkup(
    <OverviewPage
      reading={reading(state) as Parameters<typeof OverviewPage>[0]['reading']}
      creating={false}
      onCompare={() => undefined}
      onOpen={() => undefined}
    />,
  );
const withNumbers = (change = {}) => page({ data: readOverview(overview(change)) });
/** What stands in one field, and the markup that says how it looks. */
const figure = (html: string, name: string) => {
  const inner = html.match(new RegExp(`data-figure="${name}">(.*?)</div>`))![1];
  return { said: text(inner), looks: /class="(number|no-data)"/.exec(inner)![1] };
};

describe('the overview', () => {
  it('has both ways to begin, of the same rank, whatever became of the numbers', () => {
    for (const state of [
      {},
      { problem: { kind: 'offline', words: '', status: null } },
      { data: readOverview(overview()) },
    ] as State[]) {
      const html = page(state);
      const begin = html.match(/<div class="begin">(.*?)<\/div>/)![1];
      const looks = [...begin.matchAll(/class="(btn[^"]*)"[^>]*>([^<]*)</g)].map((m) => [
        m[2],
        m[1],
      ]);
      expect(looks).toEqual([
        ['Launch Demo Scenario', 'btn btn-primary'],
        ['Compare 50% Conditions', 'btn btn-primary'],
      ]);
      expect(begin).toMatch(/href="lab\.html\?launch=SYN-[0-9A-Z]{10}"/);
    }
  });

  it('every number with what it counts, and in words what is not counted', () => {
    const html = withNumbers();
    const said = Object.fromEntries(
      ['total', 'vehicles', 'completed', 'failed', 'unconfirmed', 'cancelled', 'running'].map(
        (name) => [name, figure(html, name).said],
      ),
    );
    expect(said).toEqual({
      total: 'All sessions 7',
      vehicles: 'Different vehicles 6',
      completed: 'Completed 3',
      failed: 'Failed 1',
      unconfirmed: 'Unconfirmed 2',
      cancelled: 'Cancelled 1',
      running: 'Running 0',
    });
    expect(figure(html, 'completed-share').said).toBe('Completed 75 % of 4 with a confirmed end');
    expect(figure(html, 'failed-share').said).toBe('Failed 25 % of 4 with a confirmed end');
    expect(text(html)).toContain('Not part of these shares: 2 unconfirmed, 1 cancelled.');
    expect(figure(html, 'median').said).toBe('Median 1055 s n = 2');
    expect(figure(html, 'p95').said).toBe('95 of 100 took at most (P95) 1200 s n = 2');
    expect(text(html)).toContain('Duration of completed updates, in virtual time');
    expect(text(html)).toContain(
      'Left out: 1 completed, because no report says when the download began.',
    );
  });

  it('"No data" and a real zero say something else and look different', () => {
    const none = withNumbers({
      rates: { denominator: 0, completed_pct: null, failed_pct: null },
      durations: { sample: 0, left_out: 0, median_ms: null, p95_ms: null },
    });
    const zero = withNumbers({
      rates: { denominator: 4, completed_pct: '0.0', failed_pct: '100.0' },
    });
    for (const name of ['completed-share', 'failed-share', 'median', 'p95']) {
      expect(figure(none, name).said).toContain('No data');
      expect(figure(none, name).said).not.toMatch(/0 (%|s)\b/);
      expect(figure(none, name).looks).toBe('no-data');
    }
    expect(figure(zero, 'completed-share')).toEqual({
      said: 'Completed 0 % of 4 with a confirmed end',
      looks: 'number',
    });
  });

  it('each open finding leads to its vehicle, and a list that is not whole says so', () => {
    const html = withNumbers();
    expect(html).toContain(`href="?session=${ID(4)}">SYN-VEHICLE4</a>`);
    expect(text(html)).toContain('SYN-VEHICLE4 High Download stalled');
    expect(text(html)).not.toContain('are listed');
    // Its time counts from the start of the simulation, other pages count from the download.
    expect(html).not.toMatch(/560 s|560000|t = /);
    const [one] = overview().open_findings.items;
    const items = Array.from({ length: 20 }, (_, n) => ({
      ...one,
      session_id: ID(100 + n),
      synthetic_code: `SYN-MANY${n}`,
    }));
    const found = { ...overview().open_findings, total: 31, high: 31, items };
    const more = withNumbers({ open_findings: found });
    const table = more.match(/<table[^>]*data-open-findings.*?<\/table>/)![0];
    const links = [...table.matchAll(/href="\?session=([^"]+)">(SYN-MANY\d+)</g)];
    expect(links.map(([, id, code]) => [id, code])).toEqual(
      items.map((item) => [item.session_id, item.synthetic_code]),
    );
    expect(text(more)).toContain('20 of 31 are listed, the most severe first.');
  });

  it('without a session it is empty and shows no number at all', () => {
    const zero = Object.fromEntries(Object.keys(overview().sessions).map((name) => [name, 0]));
    const html = withNumbers({ sessions: zero, recent: [] });
    expect(text(html)).toContain('No session yet');
    expect(html).not.toContain('data-figure');
  });

  it('old numbers say that they are old, and how old', () => {
    const data = readOverview(overview());
    const readAt = { clock: new Date(2027, 0, 1, 10, 3, 20).getTime(), ticks: ticks() - 45_000 };
    const fresh = page({ data, readAt: { ...readAt, ticks: ticks() } });
    expect(text(fresh)).toMatch(/Read at 10:03:20, clock time\. Read again/);
    // With a problem the age stands there at once, however young the numbers are.
    for (const kind of ['offline', 'refused'] as const) {
      const young = { ...readAt, ticks: ticks() - 3_000 };
      const problem = { kind, words: 'The database is unavailable.', status: null };
      expect(text(page({ data, readAt: young, problem }))).toContain('clock time , 3 s old');
      expect(text(page({ data, readAt: young }))).not.toContain('old');
    }
    const aged = page({ data, readAt });
    expect(text(aged)).toContain('Read at 10:03:20, clock time , 45 s old');
    const away = page({ data, readAt, problem: { kind: 'offline', words: '', status: null } });
    expect(text(away)).toContain(
      'The backend does not answer. What stands here is not current. Read at 10:03:20, clock time , 45 s old',
    );
    expect(away).toContain('role="alert"');
    expect([119_999, 120_000, 7_199_999, 7_200_000].map(ageWords)).toEqual([
      '119 s old',
      '2 min old',
      '119 min old',
      '2 h old',
    ]);
  });

  it('loading, no connection and a refusal without numbers are three different things', () => {
    const states: State[] = [
      {},
      { problem: { kind: 'offline', words: '', status: null } },
      { data: readOverview(overview()) },
    ];
    for (const state of states) expect(page(state).match(/<h1>/g)).toHaveLength(1);
    expect(text(page({}))).toContain('Loading the overview…');
    expect(text(page({ problem: { kind: 'offline', words: '', status: null } }))).toContain(
      'No connection to the backend',
    );
    const words = 'The database is unavailable.';
    expect(text(page({ problem: { kind: 'refused', words, status: 503 } }))).toContain(
      `The overview could not be loaded ${words} Try again`,
    );
  });
});

describe('the code of a demo', () => {
  it('has ten characters from 0-9A-Z, each equally likely', () => {
    const codes = Array.from({ length: 50 }, () => neutralCode());
    for (const code of codes) expect(code).toMatch(/^SYN-[0-9A-Z]{10}$/);
    expect(new Set(codes).size).toBe(50);
    // One byte at a time, each of the 256 in turn: the last four are thrown away.
    let next = 0;
    const all = (bytes: Uint8Array) =>
      bytes.forEach((_, i) => (bytes[i] = i === 0 ? next++ % 256 : 255));
    const many = Array.from({ length: 360 }, () => neutralCode(all).slice(4)).join('');
    const counts = [...'0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'].map((c) => many.split(c).length - 1);
    expect(new Set(counts)).toEqual(new Set([100]));
  });
});

describe('the history', () => {
  const history = (rows: object[], more: object = {}) =>
    renderToStaticMarkup(
      <HistoryPage
        reading={
          reading({
            data: { rows: rows.map(readSessionRow), next: 'older' },
            ...more,
          }) as Parameters<typeof HistoryPage>[0]['reading']
        }
        cursor={null}
        newer={undefined}
        onOpen={() => undefined}
        onSave={() => Promise.resolve({ outcome: 'done', reason: '' })}
      />,
    );
  const cells = (html: string) =>
    [...html.matchAll(/data-cell="(\w+)">(.*?)<\/td>/g)].map(([, name, inner]) => [
      name,
      text(inner),
    ]);

  it('each fact in a column of its own', () => {
    const html = history([session(1)]);
    const head = [...html.matchAll(/<th scope="col">(.*?)<\/th>/g)].map(([, name]) => name);
    expect(head).toEqual([
      'Session',
      'Vehicle',
      'Version from',
      'Version to',
      'Started, clock time',
      'Duration, virtual time',
      'Simulation',
      'Reported end',
      'Save the report',
    ]);
    expect(html).toContain(`<a href="?session=${ID(1)}">${ID(1)}</a>`);
    const row = Object.fromEntries(cells(html));
    expect(row.started).toMatch(/^2027-01-01 \d\d:\d\d:01$/);
    expect(row).toMatchObject({
      vehicle: 'SYN-VEHICLE1',
      from: 'SYN-1.4.0',
      to: 'SYN-1.5.0',
      duration: '1095 s',
      runner: 'Ended',
      outcome: 'Completed',
      report: 'HTML report of SYN-VEHICLE1 JSON report of SYN-VEHICLE1',
    });
  });

  it('an end that nobody confirmed is never called completed or failed', () => {
    const said = (runner_state: string, observed_outcome: string) => {
      const row = session(1, { runner_state, observed_outcome, started_at: null });
      return Object.fromEntries(cells(history([row])));
    };
    expect(said('FINISHED', 'UNCONFIRMED')).toMatchObject({
      runner: 'Ended',
      outcome: 'Unconfirmed',
    });
    expect(said('CANCELLED', 'PENDING')).toMatchObject({
      runner: 'Cancelled',
      outcome: 'Not known',
    });
    expect(said('CREATED', 'PENDING')).toMatchObject({ started: '–', outcome: 'Not known' });
    for (const outcome of ['UNCONFIRMED', 'PENDING', 'CANCELLED'])
      expect(said('FINISHED', outcome).outcome).not.toMatch(/completed|failed/i);
  });

  it('a cursor that the server refuses leads back to the newest page', () => {
    const words = 'The request is not valid.';
    const html = renderToStaticMarkup(
      <HistoryPage
        reading={reading({ problem: { kind: 'refused', words, status: 422 } })}
        cursor="wrong"
        newer={undefined}
        onOpen={() => undefined}
        onSave={() => Promise.resolve({ outcome: 'done', reason: '' })}
      />,
    );
    expect(text(html)).toContain(`There is no such page of the history ${words} Newest`);
    expect(html).toContain('href="?view=history"');
  });
});
