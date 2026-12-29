import { describe, expect, it } from 'vitest';
import rawStreams from './fixtures/live/live-streams.json';
import rawExpected from './fixtures/live/live-expected.json';
import { LIMITS, LiveClient, RetryWait } from '@/source/live';

interface FixtureMessage {
  event: string;
  id: string | null;
  data: unknown;
}
interface Fixture {
  name: string;
  session_id: string;
  messages: FixtureMessage[];
}
interface ExpectedState {
  viewHash: string | null;
  S: number;
  T: number;
  p: number;
  stage: number[];
  chartHash: string | null;
  chartLength: number;
  logHash: string | null;
  logLength: number;
  hole: [number, number] | null;
  stale: boolean;
  over: boolean;
}
const streams = rawStreams as unknown as { scenarios: Fixture[] };
const expected = rawExpected as unknown as {
  scenarios: { name: string; session_id: string; states: ExpectedState[] }[];
};

function stable(value: unknown): string {
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(stable).join(',')}]`;
  const object = value as Record<string, unknown>;
  return `{${Object.keys(object)
    .sort()
    .map((key) => `${JSON.stringify(key)}:${stable(object[key])}`)
    .join(',')}}`;
}
async function sha(value: unknown): Promise<string> {
  const bytes = new TextEncoder().encode(stable(value));
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('');
}
async function actual(client: LiveClient): Promise<ExpectedState> {
  const s = client.state();
  return {
    viewHash: s.view === null ? null : await sha(s.view),
    S: s.S,
    T: s.T,
    p: s.p,
    stage: [...s.stage],
    chartHash: s.chart.length === 0 ? await sha([]) : await sha(s.chart),
    chartLength: s.chart.length,
    logHash: s.log.length === 0 ? await sha([]) : await sha(s.log),
    logLength: s.log.length,
    hole: s.hole === null ? null : [s.hole[0], s.hole[1]],
    stale: s.stale,
    over: s.over,
  };
}
async function feed(client: LiveClient, message: FixtureMessage): Promise<string | null> {
  return client.handleMessage(message.event, message.data);
}

describe('live client equals the Python reference after every recorded message', () => {
  for (const scenario of streams.scenarios) {
    it(`${scenario.name}: view, history and positions agree message by message`, async () => {
      const want = expected.scenarios.find((s) => s.name === scenario.name)!.states;
      const client = new LiveClient(scenario.session_id);
      expect(await actual(client)).toEqual(want[0]);
      for (let i = 0; i < scenario.messages.length; i += 1) {
        await feed(client, scenario.messages[i]);
        expect(
          await actual(client),
          `${scenario.name} after message ${i + 1} (${scenario.messages[i].event})`,
        ).toEqual(want[i + 1]);
      }
      const ended = scenario.messages.some((m) => m.event === 'end');
      expect(client.finished()).toBe(ended);
      expect(client.link).toBe('live');
      expect(client.p).toBe(client.S);
      if (scenario.messages.length > 100) expect(client.chart.length).toBeGreaterThan(0);
      expect(client.log.length).toBeGreaterThan(0);
    });
  }
});

describe('live client limit and failure rules', () => {
  const base = streams.scenarios[0];
  const finalState = [...base.messages].reverse().find((m) => m.event === 'state')!.data as Record<
    string,
    unknown
  >;
  const firstEvent = base.messages.find((m) => m.event === 'session_event')!.data as Record<
    string,
    unknown
  >;

  function snapshotAt(
    head: number,
    state: Record<string, unknown> = finalState,
  ): Record<string, unknown> {
    return {
      ...state,
      last_event_id: head,
      evaluated_sim_ms: head,
      session: { ...(state.session as Record<string, unknown>), last_event_id: head, sim_ms: head },
    };
  }
  function event(n: number, sample = true): Record<string, unknown> {
    return {
      ...firstEvent,
      event_id: n,
      sim_ms: n,
      event_type: 'TELEMETRY_RECEIVED',
      schema_version: 1,
      payload: {},
      sample: sample
        ? {
            source_sequence: n,
            source_sim_ms: n,
            delivered_sim_ms: n,
            retained_bytes: n,
            displayed_progress_pct: '1.000',
            throughput_mbps: '1.000',
          }
        : null,
    };
  }

  it('an event of another session ends the connection and is never stored', () => {
    const client = new LiveClient(base.session_id);
    expect(client.event({ ...firstEvent, session_id: 'another-session' })).toBe('foreign');
    expect(client.p).toBe(0);
    expect(client.stage).toEqual([]);
  });

  it('a missing number is never guessed and an invalid answer is never shown', () => {
    const hole = new LiveClient(base.session_id);
    expect(hole.event(event(2))).toBe('hole');
    expect(hole.p).toBe(0);
    expect(hole.stage).toEqual([]);
    const bad = new LiveClient(base.session_id);
    const broken = event(1, true);
    (broken.sample as Record<string, unknown>).retained_bytes = 'not a number';
    expect(bad.event(broken)).toBe('invalid');
    expect(bad.p).toBe(0);
    expect(bad.stage).toEqual([]);
    expect(bad.view).toBeNull();
  });

  it('doubles are recognised by position, and a view or clock never goes backwards', () => {
    const client = new LiveClient(base.session_id);
    client.show(snapshotAt(1));
    expect(client.event(event(1))).toBeNull();
    expect(client.event(event(1))).toBeNull();
    expect(client.p).toBe(1);
    expect(client.stage).toEqual([]);
    client.show(snapshotAt(5));
    client.clock({
      session_id: base.session_id,
      last_event_id: 5,
      sim_ms: 100,
      achieved_speed: 60,
      age_ms: 0,
    });
    const shown = client.state();
    client.clock({
      session_id: base.session_id,
      last_event_id: 5,
      sim_ms: 99,
      achieved_speed: 1,
      age_ms: 500,
    });
    expect(client.T).toBe(100);
    expect(client.state().view).toEqual(shown.view);
    client.show(snapshotAt(4));
    expect(client.S).toBe(5);
  });

  it('a link that is not live never shows the old view as current', () => {
    const client = new LiveClient(base.session_id);
    client.show(snapshotAt(5));
    expect(client.viewCurrent).toBe(true);
    client.disconnect();
    expect(client.link).toBe('reconnecting');
    expect(client.viewCurrent).toBe(false);
    client.clock({
      session_id: base.session_id,
      last_event_id: 5,
      sim_ms: 100,
      achieved_speed: 60,
      age_ms: 0,
    });
    expect(client.viewCurrent).toBe(false);
    expect(client.handleMessage('resync', null)).toBe('resync');
    expect(client.stale).toBe(true);
    expect(client.view).not.toBeNull();
  });

  it('a full staging area asks for one snapshot; success empties it, failure drops it and keeps p', () => {
    const client = new LiveClient(base.session_id);
    for (let n = 1; n < LIMITS.stage; n += 1) expect(client.event(event(n))).toBeNull();
    expect(client.stage).toHaveLength(LIMITS.stage - 1);
    expect(client.event(event(LIMITS.stage))).toBe('snapshot');
    expect(client.stage).toHaveLength(LIMITS.stage);
    expect(client.recover(snapshotAt(LIMITS.stage))).toBe(true);
    expect(client.afterSnapshot()).toBeNull();
    expect(client.stage).toEqual([]);
    expect(client.p).toBe(LIMITS.stage);
    expect(client.S).toBe(LIMITS.stage);
    expect(client.stale).toBe(false);
    const failed = new LiveClient(base.session_id);
    for (let n = 1; n <= LIMITS.stage; n += 1) failed.event(event(n));
    expect(failed.recover({ nonsense: true })).toBe(false);
    expect(failed.afterSnapshot()).toBe('unavailable');
    expect(failed.stage).toEqual([]);
    expect(failed.p).toBe(0);
    expect(failed.stale).toBe(true);
  });

  it('rings keep 1,200 chart points and 500 log lines and a hole behind the rings is recorded', () => {
    const client = new LiveClient(base.session_id);
    client.recover(snapshotAt(1300));
    expect(client.hole).toEqual([0, 100]);
    expect(client.p).toBe(100);
    expect(client.chart).toEqual([]);
    expect(client.log).toEqual([]);
    const filled = new LiveClient(base.session_id);
    expect(filled.recover(snapshotAt(1199))).toBe(true);
    for (let n = 1; n <= 1199; n += 1) expect(filled.event(event(n))).toBeNull();
    for (let n = 1200; n <= 1300; n += 1) expect(filled.event(event(n))).toBeNull();
    expect(filled.recover(snapshotAt(1300))).toBe(true);
    expect(filled.p).toBe(1300);
    expect(filled.chart).toHaveLength(1200);
    expect(filled.log).toHaveLength(500);
    expect(filled.chart[0][1]).toBe(101);
    expect(filled.log[0][0]).toBe(801);
  });

  it('every cut after every recorded message marks the link not live and keeps the last position', async () => {
    let cuts = 0;
    for (const scenario of streams.scenarios) {
      for (let cut = 1; cut <= scenario.messages.length; cut += 1) {
        const client = new LiveClient(scenario.session_id);
        for (let i = 0; i < cut; i += 1) await feed(client, scenario.messages[i]);
        const before = { S: client.S, p: client.p };
        client.disconnect();
        expect(client.link).toBe('reconnecting');
        expect(client.viewCurrent).toBe(false);
        expect({ S: client.S, p: client.p }).toEqual(before);
        cuts += 1;
      }
    }
    expect(cuts).toBeGreaterThan(800);
  });
});

describe('reconnect waits follow the reference', () => {
  it('waits 1, 2, 4, 8, 16, then 30 seconds with a little chance in it, and progress resets', () => {
    const wait = new RetryWait();
    const flat = () => 0.5;
    expect([1, 2, 3, 4, 5, 6, 7].map(() => wait.next(flat))).toEqual([1, 2, 4, 8, 16, 30, 30]);
    const low = new RetryWait().next(() => 0);
    const high = new RetryWait().next(() => 1);
    expect(low).toBeCloseTo(0.8);
    expect(high).toBeCloseTo(1.2);
    const reset = new RetryWait();
    reset.next(flat);
    reset.next(flat);
    reset.progress();
    expect(reset.next(flat)).toBe(1);
  });
});

describe('the public state, clock and event-kind corrections', () => {
  it('accepts OPERATOR_PAUSED and RESTART_PAUSED as real sessions do', () => {
    const states = new Set<string>();
    for (const scenario of streams.scenarios) {
      for (const message of scenario.messages) {
        if (message.event === 'state')
          states.add((message.data as { session: { runner_state: string } }).session.runner_state);
      }
    }
    expect(states.has('OPERATOR_PAUSED')).toBe(true);
    expect(states.has('RESTART_PAUSED')).toBe(true);
    expect(states.has('PAUSED')).toBe(false);
  });

  it('accepts a clock with empty achieved_speed and age_ms', () => {
    const scenario = streams.scenarios.find((s) => s.name.startsWith('normal speed'))!;
    const clock = scenario.messages.find(
      (m) => m.event === 'clock' && (m.data as { achieved_speed: unknown }).achieved_speed === null,
    )!.data;
    expect((clock as { achieved_speed: unknown }).achieved_speed).toBeNull();
    const client = new LiveClient(scenario.session_id);
    expect(client.handleMessage('clock', clock)).toBeNull();
    expect(client.handleMessage('clock', { ...(clock as object), age_ms: null })).toBeNull();
    expect(client.clock({ ...(clock as object), session_id: 'another' } as unknown)).toBe(false);
  });

  it('refuses event kinds that are never public and does not store them', () => {
    const event = streams.scenarios[0].messages.find((m) => m.event === 'session_event')!
      .data as Record<string, unknown>;
    const client = new LiveClient(streams.scenarios[0].session_id);
    expect(
      client.event({
        ...event,
        event_id: 1,
        event_type: 'STAGE_CHANGED',
        payload: { from_stage: 'DOWNLOADING', to_stage: 'VERIFYING' },
      }),
    ).toBe('invalid');
    expect(client.p).toBe(0);
    expect(client.stage).toEqual([]);
    expect(client.log).toEqual([]);
  });
});
