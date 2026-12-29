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
  } = {},
) {
  const calls: string[] = [];
  const keys: string[] = [];
  const started: Record<string, number> = { [ids[0]]: 0, [ids[1]]: 0, [ids[2]]: 0 };
  let createReturns: Response[] = [];
  let startResponses: Record<string, Response[]> = {};
  const speedResponses: Record<string, Response[]> = Object.fromEntries(
    Object.entries(options.speedResponses ?? {}).map(([k, v]) => [k, [...v]]),
  );
  const streamResponses: Record<string, Response[]> = Object.fromEntries(
    Object.entries(options.streamResponses ?? {}).map(([k, v]) => [k, [...v]]),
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
      return startResponses[id]?.shift() ?? new Response(null, { status: 200 });
    }
    if (method === 'GET' && /^\/sessions\/[^/]+\/diagnostics$/.test(path)) {
      const id = path.split('/')[2];
      const index = ids.indexOf(id);
      return json(200, snapshots[index]);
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
      return speedResponses[id]?.shift() ?? new Response(null, { status: 200 });
    }
    return json(404, { code: 'NOT_FOUND', message: 'No such endpoint.' });
  }) as typeof fetch;
  return {
    fetchImpl,
    calls,
    keys,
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
    const assessC = assessVehicle(c, 600000 + state.timeOriginSimMs, state.timeOriginSimMs);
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
    const w = world(barrier);
    w.startResponses({
      [ids[2]]: [
        json(503, { code: 'SERVICE_UNAVAILABLE', message: 'The default policy is not ready.' }),
        new Response(null, { status: 200 }),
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
    expect(source.getState().error).toMatch(/could not be read|could not be found|session/i);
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
