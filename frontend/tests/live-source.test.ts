import { describe, expect, it, vi } from 'vitest';
import rawStreams from './fixtures/live/live-streams.json';
import { assessVehicle } from '@/diagnosis';
import { createLiveSource } from '@/source/live';

interface Message {
  event: string | null;
  id: string | null;
  data: unknown;
}
interface Scenario {
  name: string;
  session_id: string;
  messages: Message[];
}
const scenarios = (rawStreams as unknown as { scenarios: Scenario[] }).scenarios;
const bundles = scenarios.filter((s) => s.name.startsWith('bundle '));
const ids = bundles.map((s) => s.session_id);
function barrierOf(s: Scenario): Record<string, unknown> {
  return s.messages.find(
    (m) =>
      m.event === 'state' &&
      (m.data as { session: { runner_state: string } }).session.runner_state === 'OPERATOR_PAUSED',
  )!.data as Record<string, unknown>;
}
function finalOf(s: Scenario): Record<string, unknown> {
  return [...s.messages].reverse().find((m) => m.event === 'state')!.data as Record<
    string,
    unknown
  >;
}
const barrier = bundles.map(barrierOf);
const finals = bundles.map(finalOf);
const base = 'http://live.test/api/v1';

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}
/** The real server answers a command with the vehicle and its state. */
const answered = (id: string, runner_state = 'RUNNING') => json(200, { id, runner_state });
function sse(messages: Message[], signal: AbortSignal | undefined, hang: boolean): Response {
  const encoder = new TextEncoder();
  let close = () => undefined as void;
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const m of messages) {
        if (m.event !== null)
          controller.enqueue(
            encoder.encode(`event: ${m.event}\ndata: ${JSON.stringify(m.data)}\n\n`),
          );
      }
      close = () => controller.close();
      if (!hang) close();
      else if (signal !== undefined)
        signal.addEventListener('abort', () => close(), { once: true });
    },
    cancel() {
      close();
    },
  });
  return new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } });
}

function world(
  snapshots: Record<string, unknown>[],
  options: {
    hang?: boolean;
    onStream?: (id: string, signal: AbortSignal | undefined) => void;
    streamResponses?: Record<string, Response[]>;
    speedResponses?: Record<string, Response[]>;
    pauseResponses?: Record<string, Response[]>;
    resumeResponses?: Record<string, Response[]>;
  } = {},
) {
  const calls: string[] = [];
  const keys: string[] = [];
  const patchBodies: string[] = [];
  const started: Record<string, number> = { [ids[0]]: 0, [ids[1]]: 0, [ids[2]]: 0 };
  let createReturns: Response[] = [];
  let startResponses: Record<string, Response[]> = {};
  const speedResponses: Record<string, Response[]> = Object.fromEntries(
    Object.entries(options.speedResponses ?? {}).map(([k, v]) => [k, [...v]]),
  );
  const streamResponses: Record<string, Response[]> = Object.fromEntries(
    Object.entries(options.streamResponses ?? {}).map(([k, v]) => [k, [...v]]),
  );
  const pauseResponses: Record<string, Response[]> = Object.fromEntries(
    Object.entries(options.pauseResponses ?? {}).map(([k, v]) => [k, [...v]]),
  );
  const resumeResponses: Record<string, Response[]> = Object.fromEntries(
    Object.entries(options.resumeResponses ?? {}).map(([k, v]) => [k, [...v]]),
  );
  const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    const method = init?.method ?? 'GET';
    const path = url.replace(base, '');
    calls.push(`${method} ${path}`);
    if (method === 'POST' && path === '/comparisons/50') {
      keys.push(String(new Headers(init?.headers).get('Idempotency-Key')));
      if (createReturns.length > 0) return createReturns.shift()!;
      return json(201, { session_ids: ids });
    }
    const start = /^\/sessions\/([^/]+)\/start$/.exec(path);
    if (method === 'POST' && start !== null) {
      const id = start[1];
      started[id] += 1;
      return startResponses[id]?.shift() ?? answered(id);
    }
    const pause = /^\/sessions\/([^/]+)\/pause$/.exec(path);
    if (method === 'POST' && pause !== null)
      return pauseResponses[pause[1]]?.shift() ?? answered(pause[1], 'OPERATOR_PAUSED');
    const resume = /^\/sessions\/([^/]+)\/resume$/.exec(path);
    if (method === 'POST' && resume !== null)
      return resumeResponses[resume[1]]?.shift() ?? answered(resume[1]);
    if (method === 'GET' && /^\/sessions\/[^/]+\/diagnostics$/.test(path)) {
      const id = path.split('/')[2];
      const index = ids.indexOf(id);
      if (index < 0) return json(404, { code: 'NOT_FOUND', message: 'no such session' });
      return json(200, snapshots[index]);
    }
    const page = /^\/sessions\/([^/]+)\/events\?limit=(\d+)&after_event_id=(\d+)$/.exec(path);
    if (method === 'GET' && page !== null) {
      const events = (bundles.find((s) => s.session_id === page[1])?.messages ?? [])
        .filter((m) => m.event === 'session_event')
        .map((m) => m.data as { event_id: number });
      const items = events.filter((e) => e.event_id > Number(page[3])).slice(0, Number(page[2]));
      return json(200, { items, next_cursor: null, up_to_event_id: events.length });
    }
    if (method === 'GET' && /^\/sessions\/[^/]+\/stream/.test(path)) {
      const id = path.split('/')[2];
      options.onStream?.(id, init?.signal ?? undefined);
      const queued = streamResponses[id]?.shift();
      if (queued !== undefined) return queued;
      return sse([], init?.signal ?? undefined, options.hang ?? true);
    }
    if (method === 'PATCH' && /^\/sessions\/[^/]+\/speed$/.test(path)) {
      const id = path.split('/')[2];
      patchBodies.push(String(init?.body ?? ''));
      return speedResponses[id]?.shift() ?? answered(id);
    }
    return json(404, { code: 'NOT_FOUND', message: 'No such endpoint.' });
  }) as typeof fetch;
  return {
    fetchImpl,
    calls,
    keys,
    patchBodies,
    started,
    createReturns: (r: Response[]) => {
      createReturns = r;
    },
    startResponses: (r: Record<string, Response[]>) => {
      startResponses = r;
    },
  };
}

describe('createLiveSource at the common stop', () => {
  it('creates with a new key, starts three, and shows the server values at t = 600', async () => {
    const w = world(barrier);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, speed: 60 });
    const result = await source.play();
    expect(result.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(w.keys[0]).toMatch(/.+/);
    expect(w.started).toEqual({ [ids[0]]: 1, [ids[1]]: 1, [ids[2]]: 1 });
    await vi.waitFor(() => expect(source.getState().status).toBe('ready'));
    const state = source.getState();
    expect(state.link).toBe('live');
    expect(state.capabilities.seek).toBe(false);
    expect(state.positionMs).toBe(600000);
    expect(state.vehicles.map((v) => v.vehicle.synthetic_code)).toEqual(
      bundles.map(
        (s) =>
          barrierOf(s).session &&
          (barrierOf(s).session as { synthetic_code: string }).synthetic_code,
      ),
    );
    expect(state.vehicles.map((v) => v.vehicle.synthetic_code)).not.toContain('A');
    expect(state.vehicleSessionIds).toEqual(
      Object.fromEntries(state.vehicles.map((v, i) => [v.vehicle.synthetic_code, ids[i]])),
    );
    const [a, b, c] = state.vehicles;
    expect(a.latest_report).toMatchObject({
      displayed_progress_pct: '50',
      retained_bytes: 500000000,
      throughput_mbps: '0',
      source_sim_ms: 640000,
    });
    expect(b.latest_report).toMatchObject({
      displayed_progress_pct: '50',
      retained_bytes: 750000000,
      throughput_mbps: '10',
    });
    expect(c.latest_report).toMatchObject({
      displayed_progress_pct: '50',
      retained_bytes: 500000000,
      throughput_mbps: '10',
      source_sim_ms: 440000,
    });
    const origin = state.timeOriginSimMs;
    expect(origin).toBe(40000);
    const assessC = assessVehicle(c, 600000 + (origin ?? 0), origin ?? 0);
    expect(assessC.ownerDisplay.state).toBe('unknown');
    expect(assessC.throughput.state).toBe('unknown');
    expect(assessC.ageMs).toBe(200000);
    expect(c.result?.assessment).toBe('UNKNOWN');
    expect(c.result?.checks.find((check) => check.code === 'TELEMETRY_STALE')?.result).toBe(
      'FAILED',
    );
    expect(a.result?.assessment).toBe('ABNORMAL');
    expect(b.result?.assessment).toBe('ABNORMAL');
    expect(
      b.result?.checks.find((check) => check.code === 'PROGRESS_REPORTING_MISMATCH')?.result,
    ).toBe('FAILED');
    expect(a.result?.summary).toBe('ABNORMAL_OBSERVATION');
    source.dispose();
  });

  it('keeps the server verdict and names a missing card field instead of filling it', async () => {
    const broken = structuredClone(barrier);
    delete (broken[0].readings as Record<string, unknown>).owner_display_pct;
    const w = world(broken);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().status).toBe('error'));
    expect(source.getState().error).toContain('owner_display_pct');
    expect(source.getState().vehicles).toEqual([]);
    source.dispose();
  });

  it('the end of each vehicle comes from the snapshot: failed, completed, unconfirmed', async () => {
    const w = world(finals);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const state = source.getState();
    expect(state.ended).toBe(true);
    expect(state.vehicles.map((v) => v.observed_outcome)).toEqual([
      'FAILED',
      'COMPLETED',
      'UNCONFIRMED',
    ]);
    source.dispose();
  });

  it('positionMs is null and each vehicle has its own time when they differ', async () => {
    const times = [640000, 650000, 660000];
    const snapshots = barrier.map((snapshot, i) => {
      const copy = structuredClone(snapshot);
      copy.evaluated_sim_ms = times[i];
      (copy.session as Record<string, unknown>).sim_ms = times[i];
      return copy;
    });
    const w = world(snapshots);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const state = source.getState();
    expect(state.positionMs).toBeNull();
    expect(Object.values(state.vehiclePositionMs)).toEqual([600000, 610000, 620000]);
    expect(state.vehiclePositionMs[state.vehicles[2].vehicle.synthetic_code]).toBe(620000);
    source.dispose();
  });

  it('a restart-paused snapshot sets link restart-paused, not reconnecting', async () => {
    const snapshots = barrier.map((snapshot) => {
      const copy = structuredClone(snapshot);
      (copy.session as Record<string, unknown>).runner_state = 'RESTART_PAUSED';
      return copy;
    });
    const w = world(snapshots);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    expect(source.getState().link).toBe('restart-paused');
    expect(source.getState().paused).toBe(true);
    source.dispose();
  });
});

describe('createLiveSource commands and failures', () => {
  it('after a 503 start it reads the third state first, shows the other two, and retry repeats only the third', async () => {
    const snapshots = structuredClone(barrier);
    (snapshots[2].session as Record<string, unknown>).runner_state = 'CREATED';
    const w = world(snapshots);
    w.startResponses({
      [ids[2]]: [
        json(503, { code: 'SERVICE_UNAVAILABLE', message: 'The default policy is not ready.' }),
        answered(ids[2]),
      ],
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl });
    const first = await source.play();
    expect(first.map((r) => r.outcome)).toEqual(['done', 'done', 'not-confirmed']);
    expect(first[2].reason).toContain('default policy is not ready');
    expect(
      w.calls.filter((call) => call === `GET /sessions/${ids[2]}/diagnostics`).length,
    ).toBeGreaterThanOrEqual(2);
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    expect(source.getState().vehicles).toHaveLength(3);
    const second = await source.retry();
    expect(second.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(w.started[ids[2]]).toBe(2);
    expect(w.started[ids[0]]).toBe(1);
    source.dispose();
  });

  it('409 and 429 keep the server words and still show the other vehicles', async () => {
    const w = world(barrier);
    w.startResponses({
      [ids[1]]: [json(409, { code: 'CONFLICT', message: 'The session has already started.' })],
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl });
    const result = await source.play();
    expect(result[1]).toMatchObject({
      outcome: 'refused',
      reason: 'The session has already started.',
    });
    expect(result[0].outcome).toBe('done');
    expect(result[2].outcome).toBe('done');
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    source.dispose();
  });

  it('an unknown id gives a clear message and does not wait forever', async () => {
    const w = world(barrier);
    const source = createLiveSource({
      baseUrl: base,
      fetchImpl: w.fetchImpl,
      sessionIds: ['00000000-0000-4000-8000-000000000000'],
    });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().status).toBe('error'));
    expect(source.getState().error).toBe('This run does not exist on this backend.');
    source.dispose();
  });

  it('dispose closes all three live connections', async () => {
    const aborted: string[] = [];
    const w = world(barrier, {
      onStream: (id, signal) => {
        signal?.addEventListener('abort', () => aborted.push(id), { once: true });
      },
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(aborted.length).toBe(0));
    source.dispose();
    await vi.waitFor(() => expect([...aborted].sort()).toEqual([...ids].sort()));
  });
});

describe('createLiveSource client rules in the page', () => {
  it('429 keeps the server words for one vehicle and the others still show their result', async () => {
    const w = world(barrier, {
      speedResponses: {
        [ids[0]]: [
          json(429, { code: 'RATE_LIMITED', message: 'Too many commands for this session.' }),
        ],
      },
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const results = await source.setSpeed(60);
    expect(results[0]).toMatchObject({
      outcome: 'refused',
      reason: 'Too many commands for this session.',
    });
    expect(results[1].outcome).toBe('done');
    expect(results[2].outcome).toBe('done');
    source.dispose();
  });

  it('a lost stream is marked reconnecting, reads state and returns live without losing the position', async () => {
    const first = sse([{ event: 'state', id: null, data: barrier[0] }], undefined, false);
    const w = world(barrier, { streamResponses: { [ids[0]]: [first] } });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    const links: string[] = [];
    source.subscribe(() => links.push(source.getState().link));
    await source.startComparison();
    await vi.waitFor(() => expect(links).toContain('reconnecting'));
    await vi.waitFor(() => expect(source.getState().link).toBe('live'));
    expect(source.getState().vehicles).toHaveLength(3);
    expect(source.getState().positionMs).toBe(600000);
    source.dispose();
  });

  it('a failed creation is repeated with the same key; a successful one is not reused', async () => {
    const w = world(barrier);
    w.createReturns([
      json(503, { code: 'SERVICE_UNAVAILABLE', message: 'Try again in a moment.' }),
    ]);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl });
    expect(await source.play()).toEqual([]);
    expect(source.getState().status).toBe('error');
    const retried = await source.retry();
    expect(retried.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(w.keys).toHaveLength(2);
    expect(w.keys[0]).toBe(w.keys[1]);
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    source.dispose();
  });
});

describe('corrections', () => {
  const clone = <T>(value: T): T => structuredClone(value);

  function forbiddenWord(mutate: (snap: Record<string, unknown>) => void): Promise<string> {
    const snapshot = clone(barrier[0]);
    mutate(snapshot);
    const w = world([snapshot, clone(barrier[1]), clone(barrier[2])]);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    return source
      .startComparison()
      .then(() => vi.waitFor(() => expect(source.getState().status).toBe('error')))
      .then(() => {
        const error = source.getState().error ?? '';
        source.dispose();
        return error;
      });
  }

  it('when all three have been read to the end, link is ended, not reconnecting', async () => {
    const w = world(finals, {
      streamResponses: Object.fromEntries(
        bundles.map((scenario, i) => [ids[i], [sse(scenario.messages, undefined, false)]]),
      ),
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().link).toBe('ended'));
    expect(source.getState().ended).toBe(true);
    source.dispose();
  });

  it('three created sessions with no report are a normal state, not an error', async () => {
    const created = barrier.map((snapshot) => {
      const copy = clone(snapshot);
      copy.evidence = {
        state: 'NONE',
        last_report_source_sim_ms: null,
        last_report_delivered_sim_ms: null,
        age_ms: null,
        download_started_sim_ms: null,
      };
      copy.diagnosis = null;
      copy.findings = [];
      copy.readings = Object.fromEntries(
        Object.keys(copy.readings as object).map((key) => [
          key,
          {
            state: key === 'eta_ms' ? 'NOT_APPLICABLE' : 'NOT_REPORTED',
            value: null,
            at_sim_ms: null,
            last: null,
          },
        ]),
      );
      (copy.session as Record<string, unknown>).runner_state = 'CREATED';
      (copy.session as Record<string, unknown>).observed_outcome = 'PENDING';
      return copy;
    });
    const w = world(created);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    expect(source.getState().status).toBe('ready');
    expect(source.getState().error).toBeNull();
    expect(source.getState().vehicles.every((v) => v.latest_report === null)).toBe(true);
    expect(source.getState().vehicles.every((v) => v.result === null)).toBe(true);
    expect(source.getState().vehicles.every((v) => v.vehicle.package_size_bytes === null)).toBe(
      true,
    );
    expect(source.getState().timeOriginSimMs).toBeNull();
    expect(source.getState().positionMs).toBeNull();
    expect(Object.values(source.getState().vehiclePositionMs).every((p) => p === null)).toBe(true);
    source.dispose();
  });

  it('a successful read clears the error it answers', async () => {
    let failing = true;
    const w = world(barrier);
    const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (failing && url.endsWith('/diagnostics')) return json(503, { message: 'busy' });
      return w.fetchImpl(input, init);
    }) as typeof fetch;
    const source = createLiveSource({ baseUrl: base, fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().status).toBe('error'));
    failing = false;
    await source.retry();
    await vi.waitFor(() => expect(source.getState().status).toBe('ready'));
    expect(source.getState().error).toBeNull();
    expect(source.getState().vehicles).toHaveLength(3);
    source.dispose();
  });

  it('a new comparison closes the old three streams before it follows the new ones', async () => {
    const aborts: AbortSignal[] = [];
    const w = world(barrier, {
      onStream: (_id, signal) => {
        if (signal !== undefined) aborts.push(signal);
      },
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl });
    await source.startComparison();
    await vi.waitFor(() => expect(aborts.length).toBe(3));
    const old = aborts.splice(0, 3);
    expect(old.every((signal) => !signal.aborted)).toBe(true);
    await source.startComparison();
    await vi.waitFor(() => expect(old.every((signal) => signal.aborted)).toBe(true));
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    expect(source.getState().status).toBe('ready');
    source.dispose();
  });

  it('a refused speed is repeated with the wanted value, and a later command replaces it', async () => {
    const w = world(barrier, { speedResponses: { [ids[0]]: [json(503, { message: 'busy' })] } });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const first = await source.setSpeed(120);
    expect(first[0].outcome).toBe('not-confirmed');
    w.patchBodies.length = 0;
    const retried = await source.retry();
    expect(retried.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(w.patchBodies).toEqual(['{"speed":120}']);
    expect(source.getState().speed).toBe(120);
    source.dispose();
  });

  it('closed lists and a missing policy version are named, never shown as valid', async () => {
    expect(
      await forbiddenWord((s) => {
        (s.diagnosis as { assessment: string }).assessment = 'FINE';
      }),
    ).toContain('diagnosis.assessment');
    expect(
      await forbiddenWord((s) => {
        (s.diagnosis as { checks: { result: string }[] }).checks[0].result = 'PERFECT';
      }),
    ).toContain('diagnosis.checks[0].result');
    expect(
      await forbiddenWord((s) => {
        (s.readings as { stage: { value: string } }).stage.value = 'FLYING';
      }),
    ).toContain('readings.stage');
    expect(
      await forbiddenWord((s) => {
        (s.readings as { throughput_mbps: { state: string } }).throughput_mbps.state = 'MAYBE';
      }),
    ).toContain('readings.throughput_mbps.state');
    expect(
      await forbiddenWord((s) => {
        delete (s.policy as Record<string, unknown>).version;
        delete (s.session as Record<string, unknown>).engine_version;
      }),
    ).toMatch(/policy.version|engine_version/);
  });

  it('play after the end and pause of a vehicle that does not run send nothing and refuse with the reason', async () => {
    const ended = world(finals);
    const done = createLiveSource({ baseUrl: base, fetchImpl: ended.fetchImpl, sessionIds: ids });
    await done.startComparison();
    await vi.waitFor(() => expect(done.getState().vehicles.length).toBe(3));
    const posts = ended.calls.filter((call) => call.startsWith('POST')).length;
    expect((await done.play()).map((r) => [r.outcome, r.reason])).toEqual([
      ['refused', 'has already ended'],
      ['refused', 'has already ended'],
      ['refused', 'has already ended'],
    ]);
    expect(ended.calls.filter((call) => call.startsWith('POST')).length).toBe(posts);
    done.dispose();
    const stopped = world(barrier);
    const paused = createLiveSource({
      baseUrl: base,
      fetchImpl: stopped.fetchImpl,
      sessionIds: ids,
    });
    await paused.startComparison();
    await vi.waitFor(() => expect(paused.getState().vehicles.length).toBe(3));
    const posts2 = stopped.calls.filter((call) => call.startsWith('POST')).length;
    expect((await paused.pause()).map((r) => [r.outcome, r.reason])).toEqual([
      ['refused', 'does not run'],
      ['refused', 'does not run'],
      ['refused', 'does not run'],
    ]);
    expect(stopped.calls.filter((call) => call.startsWith('POST')).length).toBe(posts2);
    paused.dispose();
  });

  it('opening three known, created ids does not start them', async () => {
    const created = barrier.map((snapshot) => {
      const copy = clone(snapshot);
      (copy.session as Record<string, unknown>).runner_state = 'CREATED';
      return copy;
    });
    const w = world(created);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    expect(w.started).toEqual({ [ids[0]]: 0, [ids[1]]: 0, [ids[2]]: 0 });
    expect(w.calls.some((call) => call.endsWith('/start'))).toBe(false);
    expect(source.getState().paused).toBe(true);
    source.dispose();
  });

  it('no invented samples, source sequence, heartbeat or origin', async () => {
    const w = world(barrier);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const vehicle = source.getState().vehicles[0];
    expect(vehicle.result?.fresh_valid_samples).toBeNull();
    expect(vehicle.latest_report?.source_sequence).toBeNull();
    expect(vehicle.latest_report?.heartbeat).toBeNull();
    expect(vehicle.latest_report?.failure_code).toBeNull();
    source.dispose();
    const noOrigin = world(
      barrier.map((snapshot) => {
        const copy = clone(snapshot);
        (copy.evidence as Record<string, unknown>).download_started_sim_ms = null;
        return copy;
      }),
    );
    const later = createLiveSource({
      baseUrl: base,
      fetchImpl: noOrigin.fetchImpl,
      sessionIds: ids,
    });
    await later.startComparison();
    await vi.waitFor(() => expect(later.getState().vehicles.length).toBe(3));
    expect(later.getState().timeOriginSimMs).toBeNull();
    later.dispose();
  });

  it('a server that closes at once is waited for 1, then 2, not asked every second', async () => {
    const tries: number[] = [];
    const startedAt = Date.now();
    const w = world(barrier, {
      streamResponses: {
        [ids[0]]: Array.from({ length: 4 }, () => sse([], undefined, false)),
      },
    });
    const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes(`${ids[0]}/stream`)) tries.push((Date.now() - startedAt) / 1000);
      return w.fetchImpl(input, init);
    }) as typeof fetch;
    const source = createLiveSource({ baseUrl: base, fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(tries.length).toBeGreaterThanOrEqual(3), { timeout: 6000 });
    expect(tries[1] - tries[0]).toBeGreaterThan(0.7);
    expect(tries[2] - tries[1]).toBeGreaterThan(1.5);
    source.dispose();
  });
});

describe('a new command replaces the waiting repeat', () => {
  it('after a later command succeeded, retry does not send the older failed one again', async () => {
    const w = world(barrier, { speedResponses: { [ids[0]]: [json(503, { message: 'busy' })] } });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const first = await source.setSpeed(120);
    expect(first[0].outcome).toBe('not-confirmed');
    const later = await source.setSpeed(60);
    expect(later.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    w.patchBodies.length = 0;
    const again = await source.retry();
    expect(again.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(w.patchBodies).toEqual([]);
    source.dispose();
  });
});

describe('corrections', () => {
  const clone = <T>(value: T): T => structuredClone(value);
  const running = barrier.map((snapshot) => {
    const copy = clone(snapshot);
    (copy.session as Record<string, unknown>).runner_state = 'RUNNING';
    return copy;
  });
  const restarting = barrier.map((snapshot) => {
    const copy = clone(snapshot);
    (copy.session as Record<string, unknown>).runner_state = 'RESTART_PAUSED';
    return copy;
  });

  it('a run opened by its address can be replaced by a new comparison', async () => {
    const w = world(barrier);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    expect(w.started).toEqual({ [ids[0]]: 0, [ids[1]]: 0, [ids[2]]: 0 });
    const made = await source.startComparison();
    expect(made.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(w.keys).toHaveLength(1);
    expect(w.started).toEqual({ [ids[0]]: 1, [ids[1]]: 1, [ids[2]]: 1 });
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    source.dispose();
  });

  it('a command reads the state when the old view is not current, then plays all three after a restart', async () => {
    const resync = sse([{ event: 'resync', id: null, data: null }], undefined, false);
    const w = world(running, {
      streamResponses: Object.fromEntries(ids.map((id) => [id, [resync]])),
    });
    const diag = new Map<string, number>();
    let phase = false;
    const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith('/diagnostics')) {
        const url = String(input);
        const index = ids.findIndex((id) => url.includes(`/sessions/${id}/`));
        const id = index < 0 ? '' : ids[index];
        const count = (diag.get(id) ?? 0) + 1;
        diag.set(id, count);
        if (phase) return json(200, restarting[index < 0 ? 0 : index]);
        if (count === 1) return json(200, running[index < 0 ? 0 : index]);
        if (count === 2) return json(503, { message: 'busy' });
        return json(200, restarting[index < 0 ? 0 : index]);
      }
      return w.fetchImpl(input, init);
    }) as typeof fetch;
    const source = createLiveSource({ baseUrl: base, fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().link).toBe('reconnecting'));
    phase = true;
    const results = await source.play();
    expect(results.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(['live', 'restart-paused']).toContain(source.getState().link);
    source.dispose();
  });

  it('a refusal is a result, so retry does not send a 409 pause again', async () => {
    const w = world(running, {
      pauseResponses: { [ids[0]]: [json(409, { message: 'not running now' })] },
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const first = await source.pause();
    expect(first[0]).toMatchObject({ outcome: 'refused', reason: 'not running now' });
    const pauses = w.calls.filter((c) => c.includes('/pause')).length;
    const again = await source.retry();
    expect(again.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(w.calls.filter((c) => c.includes('/pause')).length).toBe(pauses);
    source.dispose();
  });

  it('retrying one not-confirmed resume leaves the two confirmed vehicles done', async () => {
    const w = world(restarting, {
      resumeResponses: {
        [ids[1]]: [json(503, { message: 'busy' }), answered(ids[1])],
      },
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const first = await source.play();
    expect(first.map((r) => r.outcome)).toEqual(['done', 'not-confirmed', 'done']);
    const again = await source.retry();
    expect(again.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(w.calls.filter((c) => c.endsWith('/resume')).length).toBe(4);
    source.dispose();
  });

  it('a 503 while opening is named and retried with the growing RetryWait', async () => {
    const w = world(barrier);
    const times: number[] = [];
    const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith('/diagnostics')) {
        times.push(Date.now());
        if (times.length <= 3) return json(503, { message: 'busy' });
      }
      return w.fetchImpl(input, init);
    }) as typeof fetch;
    const source = createLiveSource({ baseUrl: base, fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().status).toBe('error'));
    expect(source.getState().error).toContain('503');
    expect(source.getState().error).toContain('busy');
    expect(source.getState().error).not.toContain('Trying again. Trying again.');
    await vi.waitFor(() => expect(source.getState().status).toBe('ready'), { timeout: 9000 });
    expect(times.length).toBeGreaterThanOrEqual(4);
    expect(times[3] - times[2]).toBeGreaterThan(700);
    expect(times.length).toBeGreaterThanOrEqual(4);
    source.dispose();
  });
});

describe('a replaced run does not leave a second set of streams', () => {
  it('after a new run and a retry, only the new three streams are open', async () => {
    const w0 = world(barrier, { streamResponses: { [ids[0]]: [sse([], undefined, false)] } });
    let streams = 0;
    const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes('/stream')) streams += 1;
      return w0.fetchImpl(input, init);
    }) as typeof fetch;
    const source = createLiveSource({ baseUrl: base, fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(streams).toBe(3));
    await new Promise((resolve) => setTimeout(resolve, 120));
    await source.startComparison();
    await vi.waitFor(() => expect(streams).toBe(6));
    await new Promise((resolve) => setTimeout(resolve, 1150));
    await source.retry();
    await new Promise((resolve) => setTimeout(resolve, 250));
    expect(streams).toBe(6);
    source.dispose();
  });
});

describe('first known origin', () => {
  it('takes the first vehicle that has begun, not only the first vehicle', async () => {
    const snapshots = barrier.map((snapshot, i) => {
      const copy = structuredClone(snapshot);
      if (i === 0) (copy.evidence as Record<string, unknown>).download_started_sim_ms = null;
      return copy;
    });
    const w = world(snapshots);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const state = source.getState();
    expect(state.timeOriginSimMs).toBe(40000);
    expect(state.positionMs).toBeNull();
    expect(state.vehiclePositionMs[state.vehicles[0].vehicle.synthetic_code]).toBeNull();
    expect(state.vehiclePositionMs[state.vehicles[1].vehicle.synthetic_code]).toBe(600000);
    source.dispose();
  });
});

describe('502/504 are not confirmed, and run ids are in state before starts', () => {
  it('a 502 and a 504 speed answer are not-confirmed and repeatable', async () => {
    const w = world(barrier, {
      speedResponses: {
        [ids[0]]: [json(502, { message: 'Bad gateway' })],
        [ids[1]]: [json(504, { message: 'Gateway timeout' })],
      },
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const first = await source.setSpeed(60);
    expect(first.map((r) => r.outcome)).toEqual(['not-confirmed', 'not-confirmed', 'done']);
    const again = await source.retry();
    expect(again.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    source.dispose();
  });

  it('runIds are in state as soon as the creation answer arrives, before slow starts finish', async () => {
    const w = world(barrier);
    const releases: Array<() => void> = [];
    const slow = (async (input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'POST' && String(input).endsWith('/start')) {
        await new Promise<void>((resolve) => {
          releases.push(resolve);
        });
      }
      return w.fetchImpl(input, init);
    }) as typeof fetch;
    const source = createLiveSource({ baseUrl: base, fetchImpl: slow });
    const pending = source.play();
    await vi.waitFor(() => expect(source.getState().runIds).toEqual(ids));
    expect(source.getState().vehicles).toEqual([]);
    for (const release of releases) release();
    await pending;
    source.dispose();
  });
});

describe('failed replacement and single start', () => {
  it('a failed new comparison leaves the open run and its streams alone', async () => {
    const w = world(barrier);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    const before = source.getState().runIds;
    w.createReturns([json(429, { message: 'Limit live_sessions reached: 10 of 10.' })]);
    const result = await source.startComparison();
    expect(result).toEqual([]);
    expect(source.getState().notice).toContain('Limit live_sessions reached');
    expect(source.getState().status).toBe('ready');
    expect(source.getState().runIds).toEqual(before);
    expect(source.getState().vehicles).toHaveLength(3);
    expect(source.getState().link).not.toBe('none');
    source.dispose();
  });

  it('startVehicle starts only the CREATED vehicle and asks no other', async () => {
    const created = barrier.map((snapshot, i) => {
      const copy = structuredClone(snapshot);
      if (i === 0) {
        (copy.session as Record<string, unknown>).runner_state = 'CREATED';
      }
      return copy;
    });
    const w = world(created);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    await source.startComparison();
    await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
    expect(source.getState().hasUnstarted).toBe(true);
    const result = await source.startVehicle!(ids[0]);
    expect(result).toHaveLength(1);
    expect(result[0].outcome).toBe('done');
    expect(w.started).toEqual({ [ids[0]]: 1, [ids[1]]: 0, [ids[2]]: 0 });
    source.dispose();
  });
});

describe('502 start, opened ids and old results', () => {
  it('a 502 start is not confirmed, leaves the start pending and repeats', async () => {
    const w = world(barrier);
    w.startResponses({
      [ids[0]]: [json(502, { message: 'Bad gateway' }), answered(ids[0])],
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl });
    const first = await source.play();
    expect(first[0].outcome).toBe('not-confirmed');
    expect(first[1].outcome).toBe('done');
    expect(source.getState().lastResults?.[0].outcome).toBe('not-confirmed');
    const again = await source.retry();
    expect(again.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    source.dispose();
  });

  it('opening known ids puts them in state before reading', async () => {
    const w = world(barrier);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
    const pending = source.startComparison();
    expect(source.getState().runIds).toEqual(ids);
    await pending;
    expect(source.getState().runIds).toEqual(ids);
    source.dispose();
  });

  it('a new run drops the old start results', async () => {
    const w = world(barrier);
    w.startResponses({ [ids[0]]: [json(429, { message: 'Limit reached.' })] });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl });
    await source.play();
    expect(source.getState().lastResults?.[0].outcome).toBe('refused');
    await source.startComparison();
    expect(source.getState().lastResults?.[0].outcome).toBe('done');
    source.dispose();
  });
});
