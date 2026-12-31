import { describe, expect, it, vi } from 'vitest';
import type { HistoryPoint } from '@/contracts';
import { LiveClient, type LiveEvent } from '@/source/live';
import { HISTORY, reducePoints } from '@/source/live/history';
import { backend, openVehicle, recorded, type Snapshot } from './support/vehicle';

/** Numbers of reports with something to see: far from both ends and from each other. */
const SPIKE = 700;
const DIP = 1501;
const LOST = 1100;
const STAGE = 1900;
const FOUND = [1303, 1304, 1306];
const LAST = 2880;

/**
 * 14,400 s of virtual time: a report every 5 s, each with an assessment after it.  One value is
 * high once, one is low once, one report was never delivered and one stage lasts one report.
 */
function longRun(): { state: Snapshot; events: LiveEvent[] } {
  const one = recorded('bundle 0');
  const state = one.stateAt((s) => s.readings.stage.value === 'DOWNLOADING');
  const model = one.events.find((event) => event.event_type === 'TELEMETRY_RECEIVED')!;
  const other = one.events.find((event) => event.event_type === 'ASSESSMENT_CHANGED')!;
  const events: LiveEvent[] = [];
  const add = (event: LiveEvent) => events.push({ ...event, event_id: events.length + 1 });
  add({ ...one.events[0], session_id: one.id });
  for (let n = 1; n <= LAST; n += 1) {
    if (n === LOST) continue;
    const at = n * 5000;
    const sample = {
      ...model.sample!,
      source_sequence: n,
      source_sim_ms: at,
      delivered_sim_ms: at,
      reported_stage: n === STAGE ? 'RETRY_WAIT' : 'DOWNLOADING',
      retained_bytes: n * 1000,
      displayed_progress_pct: '50',
      throughput_mbps: n === SPIKE ? '99.5' : n === DIP ? '0.125' : '10',
      latency_ms: n === SPIKE + 40 ? 900 : 35,
    };
    add({ ...model, sim_ms: at, payload: { ...model.payload, source_sequence: n }, sample });
    if (n % 2 === 0) add({ ...other, sim_ms: at });
  }
  state.session.last_event_id = events.length;
  state.last_event_id = events.length;
  state.session.sim_ms = LAST * 5000;
  state.evaluated_sim_ms = LAST * 5000;
  const finding = structuredClone(
    recorded('bundle 1').last.findings[0] ?? recorded('bundle 2').last.findings[0],
  );
  const entry = { ...(finding as unknown as { evidence_history: object[] }).evidence_history[0] };
  state.findings = [
    {
      ...finding,
      sample_refs: [FOUND[0], FOUND[2]],
      evidence_history: [{ ...entry, sample_refs: [FOUND[1]] }],
    },
  ] as unknown as Snapshot['findings'];
  return { state, events };
}
const run = longRun();

async function opened(state = run.state, events = run.events) {
  const server = backend(state, events);
  const source = await openVehicle(server);
  const history = () => source.getState().detail!.history;
  await vi.waitFor(() => expect(history().read).toBe(events.length), { timeout: 10_000 });
  return { server, source, history };
}
const numbers = (points: readonly HistoryPoint[]) => points.map((point) => point.source_sequence);

describe('a run of 14,400 s', () => {
  it('stays within 1,200 points and 500 lines, and says how many reports there were', async () => {
    const { source, history } = await opened();
    const { points, log, reports, log_left_out } = history();
    expect(points.length).toBeLessThanOrEqual(1200);
    expect(points.length).toBeGreaterThan(600);
    expect(log.length).toBe(500);
    expect(reports).toBe(LAST - 1);
    expect(log.length + log_left_out).toBe(run.events.length);
    // Kept and left out together are all of them: nothing is lost without a word.
    const left = points.reduce((sum, point) => sum + point.left_out, 0);
    expect(points.length + left).toBe(LAST - 1);
    source.dispose();
  });

  it('keeps the spike, the dip, both edges of the gap, the stage and the reports of the finding', async () => {
    const { source, history } = await opened();
    const kept = new Set(numbers(history().points));
    for (const n of [
      1,
      SPIKE,
      SPIKE + 40,
      DIP,
      LOST - 1,
      LOST + 1,
      STAGE,
      STAGE + 1,
      ...FOUND,
      LAST,
    ])
      expect([n, kept.has(n)]).toEqual([n, true]);
    expect(kept.has(LOST)).toBe(false);
    const gaps = history().points.filter((point) => point.gap_before);
    expect(numbers(gaps)).toEqual([LOST + 1]);
    expect(history().stages.map((entry) => entry.stage)).toEqual([
      'DOWNLOADING',
      'RETRY_WAIT',
      'DOWNLOADING',
    ]);
    source.dispose();
  });

  it('every point is a delivered report as it came', async () => {
    const { source, history } = await opened();
    const sent = new Map(run.events.map((event) => [event.sample?.source_sequence, event.sample]));
    for (const { gap_before: _, left_out: __, ...report } of history().points)
      expect(sent.get(report.source_sequence)).toMatchObject(report);
    source.dispose();
  });

  it('the log gives up routine reports first and keeps every change', async () => {
    const { source, history } = await opened();
    const lines = history().log;
    expect(lines.filter((line) => line.stage === 'RETRY_WAIT').length).toBeGreaterThan(0);
    expect(lines.at(-1)!.event_id).toBe(run.events.length);
    source.dispose();
  });
});

describe('the reports of a finding', () => {
  it('come from the server when they passed long ago, complete and never from the points', async () => {
    // The finding is not known while the reports pass: it opens later and refers back.
    const before = structuredClone(run.state);
    before.findings = [];
    const { server, source, history } = await opened(before);
    const kept = new Set(numbers(history().points));
    expect(FOUND.some((n) => !kept.has(n))).toBe(true);
    server.log.length = 0;
    const state = structuredClone(run.state);
    state.evaluated_sim_ms += 1000;
    state.session.sim_ms += 1000;
    server.open.forEach((send) => send('state', state));
    await vi.waitFor(() => expect([...history().evidence.keys()].sort()).toEqual(FOUND));
    expect(server.log).toContain(`GET /sessions/${state.session.id}/events`);
    // They get their places on the charts as well, and the count still fits.
    const points = history().points;
    expect(numbers(points)).toEqual([...numbers(points)].sort((a, b) => a - b));
    for (const n of FOUND) expect(numbers(points)).toContain(n);
    const left = points.reduce((sum, point) => sum + point.left_out, 0);
    expect(points.length + left).toBe(LAST - 1);
    source.dispose();
  });

  it('go when the finding refers to others now', async () => {
    const { server, source, history } = await opened();
    await vi.waitFor(() => expect([...history().evidence.keys()].sort()).toEqual(FOUND));
    const state = structuredClone(run.state);
    state.evaluated_sim_ms += 1000;
    state.session.sim_ms += 1000;
    Object.assign(state.findings[0], { sample_refs: [FOUND[2], LAST], evidence_history: [] });
    server.open.forEach((send) => send('state', state));
    await vi.waitFor(() =>
      expect([...history().evidence.keys()].sort()).toEqual([FOUND[2], LAST].sort()),
    );
    source.dispose();
  });

  it('are never those of another session', async () => {
    const before = structuredClone(run.state);
    before.findings = [];
    const { server, source, history } = await opened(before);
    const own = server.events;
    server.events = own.map((event) => ({ ...event, session_id: 'of-somebody-else' }));
    server.log.length = 0;
    const next = (ms: number) => {
      const state = structuredClone(run.state);
      state.evaluated_sim_ms += ms;
      state.session.sim_ms += ms;
      server.open.forEach((send) => send('state', state));
    };
    next(1000);
    const asked = () => server.log.filter((line) => line.endsWith('/events')).length;
    await vi.waitFor(() => expect(asked()).toBeGreaterThan(1), { timeout: 5_000 });
    const kept = numbers(history().points);
    for (const n of history().evidence.keys()) expect(kept).toContain(n);
    expect(history().evidence.size).toBeLessThan(FOUND.length);
    // The right answer afterwards is taken: nothing was given up for good.
    server.events = own;
    await vi.waitFor(() => expect([...history().evidence.keys()].sort()).toEqual(FOUND), {
      timeout: 5_000,
    });
    source.dispose();
  });

  it('one that the server does not have is asked for once', async () => {
    const state = structuredClone(run.state);
    state.findings[0].sample_refs = [LOST];
    const { server, source, history } = await opened(state);
    await vi.waitFor(() => expect(history().evidence.size).toBe(1));
    const asked = () => server.log.filter((line) => line.endsWith('/events')).length;
    await vi.waitFor(() => expect(asked()).toBeGreaterThan(0));
    const before = asked();
    for (let n = 1; n <= 3; n += 1) {
      state.evaluated_sim_ms += 1000;
      state.session.sim_ms += 1000;
      server.open.forEach((send) => send('state', structuredClone(state)));
      await new Promise((resolve) => setTimeout(resolve, 600));
    }
    expect(asked()).toBe(before);
    expect(history().evidence.has(LOST)).toBe(false);
    source.dispose();
  });
});

describe('a report that is not complete', () => {
  it('ends the connection and never reaches the history, whatever is missing', () => {
    const one = recorded('bundle 0');
    const at = one.events.findIndex((event) => event.sample !== null);
    const report = one.events[at];
    for (const field of Object.keys(report.sample!)) {
      const client = new LiveClient(one.id, true);
      for (const event of one.events.slice(0, at)) expect(client.event(event)).toBeNull();
      const sample = Object.fromEntries(
        Object.entries(report.sample!).filter(([name]) => name !== field),
      );
      expect([field, client.event({ ...report, sample })]).toEqual([field, 'invalid']);
      expect(client.history!.view(0).reports).toBe(0);
      expect(client.event(report)).toBeNull();
    }
  });
});

describe('leaving points out', () => {
  const point = (n: number, change: Partial<HistoryPoint> = {}): HistoryPoint =>
    ({
      ...(run.events.find((event) => event.sample !== null)!.sample as unknown as HistoryPoint),
      source_sequence: n,
      source_sim_ms: n * 5000,
      gap_before: false,
      left_out: 0,
      ...change,
    }) as HistoryPoint;

  it('more gaps than places: the limit holds, the extremes stay, and no line crosses a gap', () => {
    // Every third report is lost, so every point is the edge of a gap.  One old value is high.
    const points = Array.from({ length: 1202 }, (_, n) =>
      point(n + 1 + Math.floor(n / 2), { gap_before: n > 0 && n % 2 === 0 }),
    );
    const high = points[101];
    expect(high.gap_before).toBe(false);
    high.throughput_mbps = '99.5';
    const kept = reducePoints(points, new Set());
    expect(kept.length).toBe(HISTORY.reducedTo);
    const place = kept.findIndex((one) => one.source_sequence === high.source_sequence);
    expect(place).toBeGreaterThan(0);
    // The reports just before it are given up with their gaps: the line stays broken there.
    expect(kept[place - 1].source_sequence).toBeLessThan(high.source_sequence - 1);
    expect(kept[place].gap_before).toBe(true);
  });

  it('a short list stays as it is', () => {
    const points = Array.from({ length: 900 }, (_, n) => point(n + 1));
    expect(reducePoints(points, new Set())).toEqual(points);
  });
});
