import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import type { FindingView, HistoryPoint } from '@/contracts';
import { EVERYTHING, NONE, filterLog, type LogFilter } from '@/components/EventLog';
import { FindingPanel } from '@/components/FindingPanel';
import { HistoryCharts, readAt } from '@/components/HistoryCharts';
import { comparedEntries } from '@/format';
import { LiveClient, type LiveSnapshot } from '@/source/live';
import { readLiveVehicle } from '@/source/live/read';
import { backend, openVehicle, vehicles, withFinding, type Recorded } from './support/vehicle';

const T0 = 40_000;
async function whole(one: Recorded) {
  const source = await openVehicle(backend(one.last, one.events));
  await vi.waitFor(() => {
    const { history } = source.getState().detail!;
    expect(history.read).toBe(history.events);
  });
  const { detail, vehicles: shown } = source.getState();
  source.dispose();
  return { detail: detail!, findings: shown[0].findings };
}
const text = (html: string) =>
  html
    .replace(/<[^>]+>/g, ' ')
    .replace(/&gt;/g, '>')
    .replace(/\s+/g, ' ')
    .trim();

/** Points at 0, 5, 10, then a gap, 40, 45, then three left out, 65. */
function points(change: Partial<HistoryPoint>[] = []): HistoryPoint[] {
  const model = vehicles()[0].events.find((event) => event.sample !== null)!
    .sample as unknown as HistoryPoint;
  return [0, 5, 10, 40, 45, 65].map((second, index) => ({
    ...model,
    source_sequence: second / 5 + 1,
    source_sim_ms: T0 + second * 1000,
    delivered_sim_ms: T0 + second * 1000,
    throughput_mbps: '10',
    retries: 0,
    latency_ms: 35,
    gap_before: second === 40,
    left_out: second === 65 ? 3 : 0,
    ...change[index],
  }));
}
const historyOf = (all: HistoryPoint[]) => ({
  points: all,
  reports: all.length + 3,
  stages: [],
  log: [],
  log_left_out: 0,
  evidence: new Map(),
  read: 9,
  events: 9,
});
const drawn = (all: HistoryPoint[], silent = false, now = 65) =>
  renderToStaticMarkup(
    <HistoryCharts
      history={historyOf(all)}
      marks={[]}
      nowSimMs={T0 + now * 1000}
      silent={silent}
      t0SimMs={T0}
    />,
  );

describe('the cursor', () => {
  it('gives the values of the same second, or says that there was no report', () => {
    const all = points();
    const at = (second: number) => readAt(all, T0 + second * 1000);
    expect(at(5)).toMatchObject({ kind: 'report', report: all[1] });
    // One second later nothing is taken over from the report before.
    expect(at(6)).toMatchObject({ kind: 'none', report: null, last: all[1] });
    expect(at(39)).toMatchObject({ kind: 'none', report: null, last: all[2] });
    expect(at(50)).toMatchObject({ kind: 'left-out', report: null, last: all[4] });
    expect(at(-1)).toMatchObject({ kind: 'before', report: null, last: null });
    expect(at(65)).toMatchObject({ kind: 'report', report: all[5] });
  });

  it('a report that arrived later was not the last one then', () => {
    const all = points([{}, { delivered_sim_ms: T0 + 8000 }]);
    expect(readAt(all, T0 + 7000).last).toBe(all[0]);
    expect(readAt(all, T0 + 8000).last).toBe(all[1]);
  });
});

describe('the four charts', () => {
  const curve = (html: string, key: string) => {
    const inner = html.match(new RegExp(`data-curve="${key}">(.*?)</g>`))![1];
    return [...inner.matchAll(/points="([^"]+)"/g)].map((match) => match[1].split(' '));
  };

  it('have the same axis, and no line crosses a gap', () => {
    const html = drawn(points());
    const xs = ['throughput', 'received', 'displayed', 'retries', 'latency'].map((key) =>
      curve(html, key).map((line) => line.map((place) => place.split(',')[0])),
    );
    for (const other of xs) expect(other).toEqual(xs[0]);
    expect(xs[0].map((line) => line.length)).toEqual([3, 3]);
    expect(html.match(/<svg/g)).toHaveLength(4);
    expect(text(html)).toMatch(
      /Throughput , Mbps.*progress , %.*Retries so far , count.*Latency , ms/,
    );
  });

  it('a value that a report leaves out breaks its own line and is never a zero', () => {
    const html = drawn(points([{}, { latency_ms: null }]));
    expect(curve(html, 'throughput').map((line) => line.length)).toEqual([3, 3]);
    // Single points stand alone at 0 s and 10 s, and nothing lies on the bottom line.
    expect(curve(html, 'latency').map((line) => line.length)).toEqual([3]);
    const latency = html.match(/data-curve="latency">(.*?)<\/g>/)![1];
    expect(latency.match(/<circle/g)).toHaveLength(2);
    expect(latency).not.toMatch(/(,|cy=")92\b/);
  });

  it('nothing is drawn after the last report; the silence after it is hatched', () => {
    const html = drawn(points(), true, 165);
    const last = Math.max(
      ...curve(html, 'throughput')
        .flat()
        .map((p) => Number(p.split(',')[0])),
    );
    const area = /<rect x="([\d.]+)"[^>]*fill="url\(#([\w-]+)\)"[^>]*data-silent/.exec(html)!;
    const hatched = Number(area[1]);
    // Real hatching and no plain area: the pattern is there, with lines, one for each chart.
    expect(html).toMatch(new RegExp(`<pattern id="${area[2]}"[^>]*><line `));
    const names = [...html.matchAll(/<pattern id="([\w-]+)"/g)].map((match) => match[1]);
    expect(new Set(names).size).toBe(4);
    expect(hatched).toBeCloseTo(last, 1);
    // The axis goes on to the present: 65 s with reports, then 100 s without any.
    const first = Number(curve(html, 'throughput')[0][0].split(',')[0]);
    const width = Number(/<rect [^>]*width="([\d.]+)"[^>]*data-silent/.exec(html)![1]);
    expect(width / (hatched - first)).toBeCloseTo(100 / 65, 2);
    expect(drawn(points(), false, 165)).not.toContain('data-silent');
  });

  it('say what was left out, and only then', () => {
    expect(text(drawn(points()))).toContain('The charts show 6 of 9 delivered reports.');
    const all = points();
    const html = renderToStaticMarkup(
      <HistoryCharts
        history={{ ...historyOf(all), reports: 6 }}
        marks={[]}
        nowSimMs={T0}
        silent={false}
        t0SimMs={T0}
      />,
    );
    expect(html).not.toContain('data-left-out');
  });
});

describe('an opened finding', () => {
  for (const code of ['DOWNLOAD_STALLED', 'PROGRESS_REPORTING_MISMATCH', 'TELEMETRY_STALE'])
    it(`${code}: rule, times, values, reports, uncertainty and next check as delivered`, async () => {
      const { detail, findings } = await whole(withFinding(code));
      const finding = findings.find((one) => one.code === code)!;
      const html = renderToStaticMarkup(
        <FindingPanel
          finding={finding}
          open
          onToggle={() => undefined}
          evidence={detail.history.evidence}
          evidenceState={detail.evidence_state}
          ageMs={655_000}
          t0SimMs={T0}
        />,
      );
      const said = text(html);
      const at = (simMs: number) => `t = ${(simMs - T0) / 1000} s`;
      expect(said).toContain(finding.threshold);
      expect(finding.threshold).toMatch(/[<>]=? ?\d+/);
      expect(said).toContain(`The condition began ${at(finding.first_seen_sim_ms)}`);
      expect(said).toContain(`Confirmed as a finding ${at(finding.detected_sim_ms)}`);
      expect(said).toContain(`Last supported by the reports ${at(finding.last_seen_sim_ms)}`);
      expect(said).toContain(finding.uncertainty);
      expect(said).toContain(finding.suggested_next_check);
      for (const { value } of comparedEntries(finding.compared_values, T0))
        expect(said).toContain(value);
      // Every report it names is there with its time, in the finding and in its history.
      const numbers = [finding, ...finding.evidence_history].flatMap((one) => one.sample_refs);
      const named = [...html.matchAll(/data-report="(\d+)" data-there="(\w+)"/g)];
      expect(named.map((match) => Number(match[1]))).toEqual(numbers);
      expect(new Set(named.map((match) => match[2]))).toEqual(new Set(['true']));
    });

  it('says what the finding is now: open, open again, suspended, resolved or ended', async () => {
    const { findings } = await whole(withFinding('DOWNLOAD_STALLED'));
    const words = (status: FindingView['status'], phase: string) => {
      const [entry] = findings[0].evidence_history;
      const finding = {
        ...findings[0],
        status,
        resolved_sim_ms: status === 'RESOLVED' ? T0 + 700_000 : null,
        evidence_history: [{ ...entry, phase, sim_ms: T0 + 600_000 }],
      } as FindingView;
      const html = renderToStaticMarkup(
        <FindingPanel
          finding={finding}
          open={false}
          onToggle={() => undefined}
          evidence={new Map()}
          evidenceState="CURRENT"
          ageMs={0}
          t0SimMs={T0}
        />,
      );
      return /<p>(.*?)\. /.exec(html)![1];
    };
    expect(words('OPEN', 'FINDING_OPENED')).toBe('Open since t = 600 s');
    expect(words('OPEN', 'FINDING_RESUMED')).toBe('Open again since t = 600 s');
    expect(words('SUSPENDED', 'FINDING_SUSPENDED')).toBe(
      'Suspended since t = 600 s: not confirmed at present',
    );
    expect(words('RESOLVED', 'FINDING_RESOLVED')).toBe('Resolved at t = 700 s');
    expect(words('ENDED_UNRESOLVED', 'FINDING_ENDED')).toBe('Ended at t = 600 s without recovery');
  });

  it('values have their unit, and a moment is a time and not a duration', () => {
    const shown = Object.fromEntries(
      comparedEntries(
        { mean_mbps: '1.25', window_end_report_sim_ms: 140_000, window_ms: 30_000, gap_pp: '12.5' },
        T0,
      ).map(({ key, value }) => [key, value]),
    );
    expect(shown).toEqual({
      mean_mbps: '1.25 Mbps',
      window_end_report_sim_ms: 't = 100 s',
      window_ms: '30 s',
      gap_pp: '12.5 percentage points',
    });
  });
});

describe('the log', () => {
  const filtered = async (change: Partial<LogFilter>) => {
    const { detail, findings } = await whole(withFinding('PROGRESS_REPORTING_MISMATCH'));
    const { log } = detail.history;
    const found = filterLog(log, findings, { ...EVERYTHING, ...change }, T0);
    return { log, found, findings };
  };

  it('filters by time, severity, stage and type, alone and together', async () => {
    const { found: all, log } = await filtered({});
    expect(all).toHaveLength(log.length);
    expect(all[0].line).toBe(log.at(-1));
    const time = await filtered({ from: '500', to: '700' });
    expect(time.found.length).toBeGreaterThan(20);
    for (const { line } of time.found) {
      expect(line.sim_ms).toBeGreaterThanOrEqual(540_000);
      expect(line.sim_ms).toBeLessThanOrEqual(740_000);
    }
    const medium = await filtered({ severity: 'MEDIUM' });
    expect(medium.found.map(({ line }) => line.event_type)).toEqual([
      'FINDING_RECOVERED',
      'FINDING_OPENED',
    ]);
    const without = await filtered({ severity: NONE });
    expect(without.found.length + medium.found.length).toBe(log.length);
    const stage = await filtered({ stage: 'INSTALLING', type: 'TELEMETRY_RECEIVED' });
    expect(stage.found.length).toBeGreaterThan(5);
    for (const { line } of stage.found)
      expect([line.stage, line.event_type]).toEqual(['INSTALLING', 'TELEMETRY_RECEIVED']);
    expect((await filtered({ severity: 'MEDIUM', stage: 'INSTALLING' })).found).toEqual([]);
  });

  it('never changes the log or the evidence', async () => {
    const { log, findings } = await filtered({});
    const before = JSON.stringify([log, findings]);
    filterLog(log, findings as FindingView[], { ...EVERYTHING, type: 'FINDING_OPENED' }, T0);
    expect(JSON.stringify([log, findings])).toBe(before);
  });
});

describe('the comparison', () => {
  it('knows when the beginning of a long run is not on the page', () => {
    const one = vehicles()[0];
    const read = (last: number) => {
      const client = new LiveClient(one.id);
      const state = { ...one.last, last_event_id: last } as LiveSnapshot;
      state.session = { ...state.session, last_event_id: last };
      client.recover(state);
      return readLiveVehicle(state, client).vehicle.beginning_left_out;
    };
    expect(read(1200)).toBe(false);
    expect(read(1201)).toBe(true);
  });
});
