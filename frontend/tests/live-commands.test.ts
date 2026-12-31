import { describe, expect, it, vi } from 'vitest';
import rawStreams from './fixtures/live/live-streams.json';
import { createLiveSource } from '@/source/live';

/**
 * Who may send what.  A small backend with real session states stands behind the source:
 * a command that the present state does not allow is answered 409, as the real one does.
 */
interface Scenario {
  name: string;
  session_id: string;
  messages: { event: string | null; data: unknown }[];
}
type Snapshot = Record<string, unknown> & { session: Record<string, unknown> };
/** 'lost': the command works, but its answer is a 502. */
type Fault = number | 'reset' | 'lost';

const base = 'http://live.test/api/v1';
const bundles = (rawStreams as unknown as { scenarios: Scenario[] }).scenarios.filter((s) =>
  s.name.startsWith('bundle '),
);
const ids = bundles.map((s) => s.session_id);
const missing = [1, 2, 3].map((n) => `00000000-0000-4000-8000-00000000000${n}`);
const ALLOWED: Record<string, { from: string[]; to: string }> = {
  start: { from: ['CREATED'], to: 'RUNNING' },
  pause: { from: ['RUNNING', 'OPERATOR_PAUSED'], to: 'OPERATOR_PAUSED' },
  resume: { from: ['OPERATOR_PAUSED', 'RESTART_PAUSED'], to: 'RUNNING' },
};

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function backend(runner = 'CREATED') {
  const sessions = new Map<string, Snapshot>(
    bundles.map((s) => {
      const state = s.messages.find((m) => m.event === 'state')!.data as Snapshot;
      const copy = structuredClone(state);
      copy.session.runner_state = runner;
      return [s.session_id, copy];
    }),
  );
  const sent: string[] = [];
  const keys: string[] = [];
  const faults = new Map<string, Fault[]>();
  const control = { away: false };
  const label = (id: string) => 'ABC'[ids.indexOf(id)] ?? '?';
  function fault(name: string): Response | null {
    if (faults.get(name)?.[0] === 'lost') return null;
    const next = faults.get(name)?.shift();
    if (next === undefined || next === 'lost') return null;
    if (next === 'reset') throw new TypeError('connection reset');
    return json(next, { message: `answer ${next}` });
  }
  const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const path = String(input).replace(base, '');
    const method = init?.method ?? 'GET';
    if (method !== 'GET') {
      const [, , id, verb] = path.split('/');
      sent.push(path === '/comparisons/50' ? 'create' : `${label(id)} ${verb}`);
    }
    if (control.away) {
      await new Promise((resolve) => setTimeout(resolve, 300));
      throw new TypeError('away');
    }
    if (path === '/comparisons/50') {
      keys.push(String(new Headers(init?.headers).get('Idempotency-Key')));
      return fault('create') ?? json(201, { session_ids: ids });
    }
    const [, , id, verb] = path.split('/');
    const session = sessions.get(id)?.session;
    if (session === undefined) return json(404, { message: 'no such session' });
    if (verb === 'diagnostics') return json(200, sessions.get(id));
    if (verb.startsWith('stream')) {
      return new Response(
        new ReadableStream({
          start(controller) {
            const gone = () => controller.error(new DOMException('aborted', 'AbortError'));
            init?.signal?.addEventListener('abort', gone, { once: true });
          },
        }),
        { status: 200, headers: { 'content-type': 'text/event-stream' } },
      );
    }
    const failed = fault(`${label(id)} ${verb}`);
    if (failed !== null) return failed;
    // The real server answers a command with the vehicle and its state.
    const { runner_state } = session;
    if (verb === 'speed') return json(200, { id, runner_state });
    const rule = ALLOWED[verb];
    if (!rule.from.includes(String(session.runner_state)))
      return json(409, { message: `The session is ${String(session.runner_state)}.` });
    session.runner_state = rule.to;
    if (faults.get(`${label(id)} ${verb}`)?.shift() === 'lost')
      return json(502, { message: 'answer lost' });
    return json(200, { id, runner_state: session.runner_state });
  }) as typeof fetch;
  /** Put a vehicle somewhere, as the server would tell it. */
  const put = (id: string, session: Record<string, unknown>) => {
    const state = sessions.get(id)!;
    Object.assign(state.session, session);
    if (session.sim_ms !== undefined) state.evaluated_sim_ms = session.sim_ms;
  };
  return {
    put,
    fetchImpl,
    sent,
    keys,
    control,
    fail: (name: string, ...list: Fault[]) => faults.set(name, list),
    take: () => sent.splice(0).sort(),
  };
}

const TIMER = 8_000;
const START = ['A start', 'B start', 'C start'];
const RESUME = ['A resume', 'B resume', 'C resume'];
const PAUSE = ['A pause', 'B pause', 'C pause'];

function make(server: ReturnType<typeof backend>, sessionIds?: string[]) {
  return createLiveSource({ baseUrl: base, fetchImpl: server.fetchImpl, sessionIds });
}
async function withTimers(body: () => Promise<void>): Promise<void> {
  vi.useFakeTimers();
  try {
    await body();
  } finally {
    vi.useRealTimers();
  }
}

describe('what the timer, "Try again", "Repeat" and "Play" may send', () => {
  for (const fault of [503, 'reset'] as const) {
    it(`nothing open, creation failed (${fault}): the timer creates with the same key`, () =>
      withTimers(async () => {
        const server = backend();
        server.fail('create', fault);
        const source = make(server);
        await source.startComparison();
        expect(server.take()).toEqual(['create']);
        await vi.advanceTimersByTimeAsync(TIMER);
        expect(server.take()).toEqual([...START, 'create']);
        expect(server.keys.length === 1 || server.keys[0] === server.keys[1]).toBe(true);
        source.dispose();
      }));
  }

  it('nothing open, creation refused (429): the timer sends nothing, "Try again" creates', () =>
    withTimers(async () => {
      const server = backend();
      server.fail('create', 429);
      const source = make(server);
      await source.startComparison();
      server.take();
      await vi.advanceTimersByTimeAsync(TIMER);
      expect(server.take()).toEqual([]);
      await source.retry();
      expect(server.take()).toEqual([...START, 'create']);
      source.dispose();
    }));

  it('run in the address, backend away: timer and "Try again" only read, then the run is there', () =>
    withTimers(async () => {
      const server = backend('OPERATOR_PAUSED');
      server.control.away = true;
      const source = make(server, ids);
      void source.startComparison();
      for (let i = 0; i < 40; i += 1) {
        await vi.advanceTimersByTimeAsync(150);
        void source.retry();
      }
      expect(server.take()).toEqual([]);
      server.control.away = false;
      await vi.advanceTimersByTimeAsync(40_000);
      expect(server.take()).toEqual([]);
      expect(source.getState().runIds).toEqual(ids);
      expect(source.getState().vehicles).toHaveLength(3);
      expect(source.getState().status).toBe('ready');
      source.dispose();
    }));

  it('run in the address does not exist: neither "Try again" nor the timer creates one', () =>
    withTimers(async () => {
      const server = backend();
      const source = make(server, missing);
      await source.startComparison();
      await source.retry();
      await vi.advanceTimersByTimeAsync(40_000);
      expect(server.take()).toEqual([]);
      expect(source.getState().runIds).toEqual(missing);
      expect(source.getState().error).toContain('does not exist');
      source.dispose();
    }));

  for (const by of ['the timer', '"Try again"'] as const) {
    it(`that run does not exist, a new one failed (503): ${by} creates with the same key`, () =>
      withTimers(async () => {
        const server = backend();
        server.fail('create', 503);
        const source = make(server, missing);
        await source.startComparison();
        await source.startComparison();
        expect(server.take()).toEqual(['create']);
        if (by === 'the timer') await vi.advanceTimersByTimeAsync(TIMER);
        else await source.retry();
        expect(server.take()).toEqual([...START, 'create']);
        expect(server.keys[0]).toBe(server.keys[1]);
        source.dispose();
      }));
  }

  it('open run, a new one failed (503): the timer sends nothing, the button uses the same key', () =>
    withTimers(async () => {
      const server = backend('RUNNING');
      const source = make(server, ids);
      await source.startComparison();
      server.fail('create', 503, 503);
      await source.startComparison();
      server.take();
      await vi.advanceTimersByTimeAsync(40_000);
      expect(server.take()).toEqual([]);
      await source.startComparison();
      expect(server.take()).toEqual(['create']);
      expect(server.keys[0]).toBe(server.keys[1]);
      source.dispose();
    }));

  for (const verb of ['pause', 'speed'] as const) {
    it(`${verb} not confirmed for one vehicle: "Repeat" sends that one, also after a failed new run`, () =>
      withTimers(async () => {
        const server = backend('RUNNING');
        const source = make(server, ids);
        await source.startComparison();
        server.fail(`A ${verb}`, 503);
        server.fail('create', 503);
        await (verb === 'pause' ? source.pause() : source.setSpeed(120));
        await source.startComparison();
        await vi.advanceTimersByTimeAsync(TIMER);
        server.take();
        const lines = await source.retry();
        expect(server.take()).toEqual([`A ${verb}`]);
        expect(lines.map((line) => line.outcome)).toEqual(['done', 'done', 'done']);
        source.dispose();
      }));
  }

  it('start not confirmed: "Repeat" sends that start; afterwards Pause and Play are normal', async () => {
    const server = backend();
    server.fail('A start', 502);
    const source = make(server);
    await source.startComparison();
    expect(server.take()).toEqual([...START, 'create']);
    await source.retry();
    expect(server.take()).toEqual(['A start']);
    await source.pause();
    expect(server.take()).toEqual(PAUSE);
    const lines = await source.play();
    expect(server.take()).toEqual(RESUME);
    expect(lines.map((line) => line.outcome)).toEqual(['done', 'done', 'done']);
    source.dispose();
  });

  it('one start not confirmed, one refused: "Repeat" leaves the line of the refused one', async () => {
    const server = backend();
    server.fail('A start', 502);
    server.fail('B start', 429);
    const source = make(server);
    const first = await source.startComparison();
    expect(first.map((line) => line.outcome)).toEqual(['not-confirmed', 'refused', 'done']);
    server.take();
    const lines = await source.retry();
    expect(server.take()).toEqual(['A start']);
    expect(lines.map((line) => line.outcome)).toEqual(['done', 'refused', 'done']);
    source.dispose();
  });

  it('start refused, then "Start this vehicle": afterwards Pause and Play are normal', async () => {
    const server = backend();
    server.fail('A start', 429);
    const source = make(server);
    await source.startComparison();
    server.take();
    const alone = await source.startVehicle!(ids[0]);
    expect(server.take()).toEqual(['A start']);
    expect(alone.map((line) => line.vehicleId)).toEqual([ids[0]]);
    await source.pause();
    expect(server.take()).toEqual(PAUSE);
    await source.play();
    expect(server.take()).toEqual(RESUME);
    source.dispose();
  });

  for (const repeat of [false, true]) {
    it(`a start worked and its answer was lost${repeat ? ', "Repeat" pressed' : ''}: Pause and Play are normal`, async () => {
      const server = backend();
      server.fail('A start', 'lost');
      const source = make(server);
      const first = await source.startComparison();
      expect(first[0].outcome).toBe('not-confirmed');
      if (repeat) await source.retry();
      server.take();
      await source.pause();
      expect(server.take()).toEqual(PAUSE);
      const lines = await source.play();
      expect(server.take()).toEqual(RESUME);
      expect(lines.map((line) => line.outcome)).toEqual(['done', 'done', 'done']);
      source.dispose();
    });
  }

  for (const next of ['pause', 'speed', 'start alone'] as const) {
    it(`the message about a refused new run goes with the next command that works: ${next}`, async () => {
      const server = backend();
      if (next === 'start alone') server.fail('A start', 429);
      const source = make(server);
      await source.startComparison();
      server.fail('create', 429);
      await source.startComparison();
      expect(source.getState().notice).toContain('No new run was created.');
      if (next === 'pause') await source.pause();
      else if (next === 'speed') await source.setSpeed(120);
      else await source.startVehicle!(ids[0]);
      expect(source.getState().notice).toBeNull();
      source.dispose();
    });
  }

  for (const [answer, known] of [
    [409, true],
    [429, true],
    [500, false],
    [503, false],
    ['reset', false],
    ['no JSON', false],
    ['two ids', false],
  ] as const) {
    it(`a new run beside an open one fails (${answer}): the page says only what is known`, async () => {
      const server = backend('RUNNING');
      const odd = { 'no JSON': 'made', 'two ids': JSON.stringify({ session_ids: ids.slice(1) }) };
      const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit) =>
        typeof answer === 'string' && answer in odd && String(input).endsWith('/comparisons/50')
          ? new Response(odd[answer as keyof typeof odd], { status: 201 })
          : server.fetchImpl(input, init)) as typeof fetch;
      const source = createLiveSource({ baseUrl: base, fetchImpl, sessionIds: ids });
      await source.startComparison();
      if (typeof answer === 'number' || answer === 'reset') server.fail('create', answer);
      await source.startComparison();
      const { notice } = source.getState();
      expect(notice?.includes('No new run was created.')).toBe(known);
      expect(notice?.includes('It is not known whether a new run was created.')).toBe(!known);
      source.dispose();
    });
  }

  it('a command pressed before the refusal does not take the message away', async () => {
    const server = backend();
    let release: () => void = () => undefined;
    const slowPause = (async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith('/pause'))
        await new Promise<void>((resolve) => {
          const before = release;
          release = () => {
            before();
            resolve();
          };
        });
      return server.fetchImpl(input, init);
    }) as typeof fetch;
    const source = createLiveSource({ baseUrl: base, fetchImpl: slowPause });
    await source.startComparison();
    server.fail('create', 429);
    const pausing = source.pause();
    await source.startComparison();
    release();
    await pausing;
    expect(source.getState().notice).toContain('No new run was created.');
    source.dispose();
  });

  it('start not confirmed, then Play instead of "Repeat": only that vehicle is started', async () => {
    const server = backend();
    server.fail('A start', 502);
    const source = make(server);
    await source.startComparison();
    server.take();
    const lines = await source.play();
    expect(server.take()).toEqual(['A start']);
    expect(lines.map((line) => line.vehicleId)).toEqual([ids[0]]);
    await source.pause();
    server.take();
    await source.play();
    expect(server.take()).toEqual(RESUME);
    source.dispose();
  });
});

describe('Play while not all vehicles have reached the shared stop', () => {
  const STOP = 640_000;
  const PLACES = {
    before: { runner_state: 'OPERATOR_PAUSED', pause_reason: 'OPERATOR', sim_ms: STOP - 19_000 },
    'at the stop': { runner_state: 'OPERATOR_PAUSED', pause_reason: 'BARRIER', sim_ms: STOP },
    past: { runner_state: 'OPERATOR_PAUSED', pause_reason: 'OPERATOR', sim_ms: STOP + 5_000 },
    ended: { runner_state: 'FINISHED', pause_reason: null, sim_ms: STOP + 455_000 },
  } as const;
  type Place = keyof typeof PLACES;
  const names = Object.keys(PLACES) as Place[];
  async function opened(places: readonly Place[], change?: Record<string, unknown>) {
    const server = backend('OPERATOR_PAUSED');
    places.forEach((place, index) => server.put(ids[index], PLACES[place]));
    if (change !== undefined) server.put(ids[0], change);
    const source = make(server, ids);
    await source.startComparison();
    return { server, source };
  }

  for (const a of names)
    for (const b of names)
      for (const c of names) {
        const places = [a, b, c];
        const waits = places.includes('before') && places.includes('at the stop');
        it(`${places.join(', ')}: ${waits ? 'who stands at the stop waits' : 'as always'}`, async () => {
          const { server, source } = await opened(places);
          const lines = await source.play();
          expect(server.take()).toEqual(
            places.flatMap((place, index) =>
              place === 'ended' || (place === 'at the stop' && waits)
                ? []
                : [`${'ABC'[index]} resume`],
            ),
          );
          expect(lines.map((line) => line.outcome)).toEqual(
            places.map((place) =>
              place === 'ended' ? 'refused' : place === 'at the stop' && waits ? 'waiting' : 'done',
            ),
          );
          source.dispose();
        });
      }

  it('says who is missing, and Play goes on with all three when it is there', async () => {
    const { server, source } = await opened(['before', 'at the stop', 'at the stop']);
    const code = String(source.getState().vehicles[0].vehicle.synthetic_code);
    expect(source.getState().sharedStop).toEqual({ sim_ms: STOP, missing: [code], coming: false });
    await source.play();
    expect(server.take()).toEqual(['A resume']);
    expect(source.getState().sharedStop).toMatchObject({ missing: [code], coming: true });
    server.put(ids[0], PLACES['at the stop']);
    await source.retry();
    expect(source.getState().sharedStop).toBeNull();
    await source.play();
    expect(server.take()).toEqual(RESUME);
    source.dispose();
  });

  it('nothing is said while the last one is just arriving by itself', async () => {
    const running = { runner_state: 'RUNNING', pause_reason: null, sim_ms: STOP - 1000 };
    const { source } = await opened(['before', 'at the stop', 'at the stop'], running);
    expect(source.getState().sharedStop).toBeNull();
    source.dispose();
  });

  it('a vehicle that never arrives is no dead end: the others go on when the person says so', async () => {
    const { server, source } = await opened(['before', 'at the stop', 'at the stop']);
    server.fail('A resume', 503, 503, 503);
    const lines = await source.play();
    expect(lines.map((line) => line.outcome)).toEqual(['not-confirmed', 'waiting', 'waiting']);
    // "Repeat" asks for that vehicle only, as before.
    server.take();
    await source.retry();
    expect(server.take()).toEqual(['A resume']);
    const all = await source.playWithoutWaiting!();
    expect(server.take()).toEqual(RESUME);
    expect(all.map((line) => line.outcome)).toEqual(['not-confirmed', 'done', 'done']);
    source.dispose();
  });

  it('one that waits after a restart of the backend is brought there as well', async () => {
    const restarted = { runner_state: 'RESTART_PAUSED', pause_reason: 'BACKEND_RESTART' };
    const { server, source } = await opened(['before', 'at the stop', 'at the stop'], restarted);
    await source.play();
    expect(server.take()).toEqual(['A resume']);
    source.dispose();
  });

  it('nobody waits for one that was cancelled before the stop', async () => {
    const cancelled = { runner_state: 'CANCELLED', pause_reason: null };
    const { server, source } = await opened(['before', 'at the stop', 'at the stop'], cancelled);
    expect(source.getState().sharedStop).toBeNull();
    await source.play();
    expect(server.take()).toEqual(['B resume', 'C resume']);
    source.dispose();
  });

  it('speed and one vehicle started alone are not concerned', async () => {
    const { server, source } = await opened(['before', 'at the stop', 'at the stop']);
    await source.setSpeed(120);
    expect(server.take()).toEqual(['A speed', 'B speed', 'C speed']);
    server.put(ids[0], { runner_state: 'CREATED', pause_reason: null, sim_ms: 0 });
    await source.startVehicle!(ids[0]);
    expect(server.take()).toEqual(['A start']);
    source.dispose();
  });
});
