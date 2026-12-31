import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import rawStreams from './fixtures/live/live-streams.json';
import { createLiveSource } from '@/source/live';

/** What the page says and sends when an answer does not come. */
interface Snapshot {
  evaluated_sim_ms: number;
  session: { runner_state: string; sim_ms: number };
}
const base = 'http://live.test/api/v1';
const bundles = (
  rawStreams as unknown as {
    scenarios: {
      name: string;
      session_id: string;
      messages: { event: string | null; data: unknown }[];
    }[];
  }
).scenarios.filter((s) => s.name.startsWith('bundle '));
const ids = bundles.map((s) => s.session_id);

/**
 * `silent`: requests that get no answer; `works`: the backend did it all the same; `broken`:
 * requests whose connection breaks at once.
 */
function backend(runner: string) {
  const states = new Map(
    bundles.map((s) => {
      const state = structuredClone(s.messages.find((m) => m.event === 'state')!.data) as Snapshot;
      state.session.runner_state = runner;
      return [s.session_id, state];
    }),
  );
  const log: string[] = [];
  const keys: (string | null)[] = [];
  const never = (_line: string) => false;
  /** Requests that somebody else answers, with this text and status 200. */
  const stranger = { answers: never, text: '' };
  /** How long a request is on its way before the backend does it. */
  const delay = (_line: string) => 0;
  const control = { silent: never, broken: never, delay, works: false, waiting: 0 };
  const speeds = new Map<string, number>();
  const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });
  const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const path = String(input).replace(`${base}/`, '').split('?')[0];
    const [, id, verb] = path.split('/');
    const create = path === 'comparisons/50';
    const line = create ? 'create' : `${'ABC'[ids.indexOf(id)]} ${verb}`;
    log.push(line);
    if (create) keys.push(new Headers(init?.headers).get('Idempotency-Key'));
    if (control.broken(line)) throw new TypeError('Failed to fetch');
    const wait = control.delay(line);
    if (wait > 0) await new Promise((resolve) => setTimeout(resolve, wait));
    if (verb === 'speed')
      speeds.set(id, (JSON.parse(String(init!.body)) as { speed: number }).speed);
    if (stranger.answers(line)) return new Response(stranger.text, { status: 200 });
    const silent = control.silent(line);
    const next = { start: 'RUNNING', resume: 'RUNNING', pause: 'OPERATOR_PAUSED' }[verb];
    if (next !== undefined && (!silent || control.works))
      states.get(id)!.session.runner_state = next;
    if (silent) {
      const { signal } = init!;
      control.waiting += 1;
      return new Promise((_resolve, reject) => {
        signal!.addEventListener('abort', () => {
          control.waiting -= 1;
          reject(new DOMException('aborted', 'AbortError'));
        });
      });
    }
    if (verb === 'stream') {
      const { signal } = init!;
      const start = (controller: ReadableStreamDefaultController) =>
        signal!.addEventListener('abort', () => controller.error(signal!.reason));
      return new Response(new ReadableStream({ start }), { status: 200 });
    }
    if (create) return ok({ session_ids: ids });
    // The real server answers a command with the vehicle and its state.
    const state = states.get(id)!;
    const { runner_state } = state.session;
    return ok(verb === 'diagnostics' ? state : { id, runner_state });
  }) as typeof fetch;
  return {
    fetchImpl,
    control,
    stranger,
    speeds,
    keys,
    log,
    states,
    take: () => log.splice(0).sort(),
  };
}
const PERHAPS =
  'It is not known whether a new run was created. Press Compare 50% Conditions again: the same request is used.';
const outcomes = (lines: readonly { outcome: string }[]) => lines.map((line) => line.outcome);
/** What was asked of the vehicles, without the reads. */
const sent = (log: string[]) => log.filter((line) => !/ (diagnostics|stream)$/.test(line));
const all = (verb: string) => ['A', 'B', 'C'].map((name) => `${name} ${verb}`);

const save = vi.fn<(name: string, content: Blob) => void>();
async function opened(server: ReturnType<typeof backend>, visible = true) {
  const browserWindow = { locks: null, visible: () => visible, watch: () => () => undefined, save };
  const { fetchImpl } = server;
  const source = createLiveSource({ baseUrl: base, fetchImpl, sessionIds: ids, browserWindow });
  await source.startComparison();
  server.take();
  return source;
}
/** The answer, or null while it is still waited for. */
function watched<T>(promise: Promise<T>) {
  const result: { value: T | null } = { value: null };
  void promise.then((value) => (result.value = value));
  return result;
}

describe('nothing waits longer than 10 s without words', () => {
  beforeEach(() => void vi.useFakeTimers());
  afterEach(() => void vi.useRealTimers());

  it('a command: not confirmed after 10 s, the state is read, the connection is free, Repeat works', async () => {
    const server = backend('RUNNING');
    const source = await opened(server);
    server.control.silent = (line) => line === 'B pause';
    const pause = watched(source.pause());
    await vi.advanceTimersByTimeAsync(9_900);
    expect(pause.value).toBeNull();
    server.take();
    await vi.advanceTimersByTimeAsync(200);
    expect(outcomes(pause.value!)).toEqual(['done', 'not-confirmed', 'done']);
    expect(pause.value![1].reason).toBe('No answer after 10 s.');
    expect(server.take()).toEqual(['B diagnostics']);
    expect(server.control.waiting).toBe(0);
    server.control.silent = () => false;
    const again = await source.retry();
    expect(outcomes(again)).toEqual(['done', 'done', 'done']);
    const asked = server.log.slice();
    expect(asked.slice(0, 3).sort()).toEqual(all('diagnostics'));
    expect(asked.filter((line) => line.endsWith('pause'))).toEqual(['B pause']);
    source.dispose();
  });

  for (const [verb, runner] of [
    ['pause', 'RUNNING'],
    ['play', 'OPERATOR_PAUSED'],
    ['play', 'CREATED'],
  ] as const) {
    it(`${verb} from ${runner} worked and only its answer was lost: Repeat sends nothing and says done`, async () => {
      const server = backend(runner);
      const source = await opened(server);
      server.control.silent = (line) => /^A (pause|resume|start)$/.test(line);
      server.control.works = true;
      const first = watched(source[verb]());
      await vi.advanceTimersByTimeAsync(10_100);
      expect(first.value![0].outcome).toBe('not-confirmed');
      server.take();
      expect(outcomes(await source.retry())).toEqual(['done', 'done', 'done']);
      expect(sent(server.take())).toEqual([]);
      source.dispose();
    });
  }

  for (const [verb, runner] of [
    ['play', 'OPERATOR_PAUSED'],
    ['play', 'CREATED'],
  ] as const) {
    it(`${verb} from ${runner} worked, the vehicle ran to the stop: Repeat does not send it past the stop`, async () => {
      const server = backend(runner);
      const source = await opened(server);
      server.control.silent = (line) => /^A (resume|start)$/.test(line);
      server.control.works = true;
      const first = watched(source[verb]());
      await vi.advanceTimersByTimeAsync(10_100);
      expect(first.value![0].outcome).toBe('not-confirmed');
      const stopped = server.states.get(ids[0])!;
      stopped.session.runner_state = 'OPERATOR_PAUSED';
      stopped.session.sim_ms += 30_000;
      stopped.evaluated_sim_ms += 30_000;
      server.control.silent = () => false;
      server.take();
      expect(outcomes(await source.retry())).toEqual(['done', 'done', 'done']);
      expect(sent(server.take())).toEqual([]);
      source.dispose();
    });
  }

  it('Repeat while the state cannot be read sends nothing; afterwards it still knows the time of the command', async () => {
    const server = backend('OPERATOR_PAUSED');
    const source = await opened(server);
    server.control.broken = (line) => line === 'B resume';
    expect(outcomes(await source.play())).toEqual(['done', 'not-confirmed', 'done']);
    server.control.broken = (line) => line === 'B diagnostics';
    server.take();
    expect((await source.retry())[1]).toMatchObject({
      outcome: 'not-confirmed',
      reason: 'The server could not be reached.',
    });
    expect(sent(server.take())).toEqual([]);
    // The first Play had not arrived: the vehicle stands where it stood, so it is sent now.
    server.control.broken = () => false;
    expect(outcomes(await source.retry())).toEqual(['done', 'done', 'done']);
    expect(sent(server.take())).toEqual(['B resume']);
    source.dispose();
  });

  for (const [who, text] of [
    ['a sign-in page', '<!doctype html><h1>Welcome! Please sign in</h1>'],
    ['nobody', ''],
    ['another service', '{"status":"ok"}'],
    ['the answer of another vehicle', JSON.stringify({ id: ids[1], runner_state: 'RUNNING' })],
  ] as const) {
    it(`${who} instead of the answer, status 200: nothing counts as done, and Repeat sends it`, async () => {
      const server = backend('RUNNING');
      const source = await opened(server);
      Object.assign(server.stranger, { text, answers: (line: string) => line === 'A pause' });
      const pause = await source.pause();
      expect(outcomes(pause)).toEqual(['not-confirmed', 'done', 'done']);
      expect(pause[0].reason).toBe(
        'The answer did not come from the simulator. Is there a sign-in page in between?',
      );
      server.stranger.answers = () => false;
      server.take();
      expect(outcomes(await source.retry())).toEqual(['done', 'done', 'done']);
      expect(sent(server.take())).toEqual(['A pause']);
      expect(server.states.get(ids[0])!.session.runner_state).toBe('OPERATOR_PAUSED');
      source.dispose();
    });
  }

  it('a created run is taken over only with three real ids', async () => {
    const server = backend('CREATED');
    Object.assign(server.stranger, {
      text: '{"session_ids":["a","b","c"]}',
      answers: (line: string) => line === 'create',
    });
    const source = createLiveSource({ baseUrl: base, fetchImpl: server.fetchImpl });
    await source.startComparison();
    expect(source.getState().runIds).toBeNull();
    expect(source.getState().error).toBe('The comparison did not name three different sessions.');
    server.stranger.answers = () => false;
    await source.retry();
    expect(source.getState().runIds).toEqual(ids);
    expect(new Set(server.keys).size).toBe(1);
    source.dispose();
  });

  it('a backend that is silent for everything: the words come all the same', async () => {
    const server = backend('RUNNING');
    const source = await opened(server);
    server.control.silent = () => true;
    const pause = watched(source.pause());
    await vi.advanceTimersByTimeAsync(11_100);
    expect(outcomes(pause.value!)).toEqual(ids.map(() => 'not-confirmed'));
    server.take();
    // Repeat reads the state first; without it nobody knows what may be sent.
    const again = watched(source.retry());
    await vi.advanceTimersByTimeAsync(10_100);
    expect(outcomes(again.value!)).toEqual(ids.map(() => 'not-confirmed'));
    expect(sent(server.take())).toEqual([]);
    server.control.silent = () => false;
    expect(outcomes(await source.retry())).toEqual(['done', 'done', 'done']);
    expect(sent(server.take())).toEqual(all('pause'));
    source.dispose();
  });

  it('the clock is set back while an answer is waited for: the words come at the same moment', async () => {
    const server = backend('RUNNING');
    const source = await opened(server);
    server.control.silent = () => true;
    const pause = watched(source.pause());
    await vi.advanceTimersByTimeAsync(5_000);
    vi.setSystemTime(Date.now() - 3_600_000);
    await vi.advanceTimersByTimeAsync(6_100);
    expect(outcomes(pause.value!)).toEqual(ids.map(() => 'not-confirmed'));
    source.dispose();
  });

  it('the clock is set back: the last update is never a time that has not been yet', async () => {
    const server = backend('RUNNING');
    const source = await opened(server);
    await vi.advanceTimersByTimeAsync(20_000);
    vi.setSystemTime(Date.now() - 3_600_000);
    // A and C answer now; B was heard of last when the clock said an hour more.
    server.control.broken = (line) => line.startsWith('B ');
    await source.pause();
    expect(Date.now() - source.getState().lastMessageAt!).toBe(0);
    source.dispose();
  });

  it('the last update of a vehicle that is not heard of keeps its millisecond', async () => {
    // The clock counts whole milliseconds, the even one parts of them: their difference changes.
    const began = Date.now();
    const parts = [0.4, 0.9, 0.1, 0.6, 0.2, 0.8];
    let asked = 0;
    const even = vi
      .spyOn(performance, 'now')
      .mockImplementation(() => Date.now() - began + parts[asked++ % parts.length]);
    const server = backend('RUNNING');
    const source = await opened(server);
    server.control.broken = (line) => line.startsWith('B ');
    await source.pause();
    const told = new Set([source.getState().lastMessageAt]);
    source.subscribe(() => told.add(source.getState().lastMessageAt));
    for (const _ of parts) {
      await vi.advanceTimersByTimeAsync(700);
      await source.pause();
    }
    expect(Date.now() - began).toBeGreaterThan(4_000);
    expect([...told]).toEqual([began]);
    source.dispose();
    even.mockRestore();
  });

  it('many presses: requests that overtake each other never leave the vehicles apart', async () => {
    const server = backend('RUNNING');
    const source = await opened(server);
    // The first request of A and the second of B are slow, so without an order they come last.
    const slow = ['A speed', 'C speed', 'B speed'];
    server.control.delay = (line) => (slow[0] === line ? (slow.shift(), 900) : 20);
    const presses = [10, 30, 10, 60, 120].map((speed) => source.setSpeed(speed));
    await vi.advanceTimersByTimeAsync(8_000);
    expect([...server.speeds.values()]).toEqual([120, 120, 120]);
    // Sent were the first press and the last one; the others share its result.
    expect(sent(server.take()).filter((line) => line.endsWith('speed'))).toHaveLength(6);
    expect((await Promise.all(presses)).map((result) => outcomes(result).join())).toEqual(
      presses.map(() => 'done,done,done'),
    );
    source.dispose();
  });

  it('Pause and Play in turn: in the end all three are where the last press wanted them', async () => {
    for (const [presses, end, requests] of [
      [['pause', 'play'], 'RUNNING', [...all('pause'), ...all('resume')]],
      [['pause', 'play', 'pause'], 'OPERATOR_PAUSED', all('pause')],
      [['pause', 'pause', 'pause'], 'OPERATOR_PAUSED', all('pause')],
      [['pause', 'play', 'pause', 'play'], 'RUNNING', [...all('pause'), ...all('resume')]],
    ] as const) {
      const server = backend('RUNNING');
      const source = await opened(server);
      server.control.delay = (line) => (line === 'A pause' ? 700 : 20);
      const results = presses.map((press) => source[press]());
      await vi.advanceTimersByTimeAsync(5_000);
      const states = [...server.states.values()].map(({ session }) => session.runner_state);
      expect(states).toEqual([end, end, end]);
      expect(sent(server.take()).sort()).toEqual([...requests].sort());
      for (const result of results)
        expect(outcomes(await result)).toEqual(['done', 'done', 'done']);
      // Afterwards the controls are free again.
      const next = source[end === 'RUNNING' ? 'pause' : 'play']();
      await vi.advanceTimersByTimeAsync(2_000);
      expect(outcomes(await next)).toEqual(['done', 'done', 'done']);
      source.dispose();
    }
  });

  it('Pause while a vehicle of a new run is still being started: it does not run on alone', async () => {
    const server = backend('CREATED');
    server.control.delay = (line) => (line === 'B start' ? 1_500 : 20);
    server.control.broken = (line) => line === 'C start';
    const source = createLiveSource({ baseUrl: base, fetchImpl: server.fetchImpl });
    const starts = source.startComparison();
    await vi.advanceTimersByTimeAsync(300);
    // The start of C broke, so the run is shown already; the start of B is on its way.
    expect(source.getState().vehicles.length).toBeGreaterThan(0);
    const pause = source.pause();
    await vi.advanceTimersByTimeAsync(4_000);
    expect(outcomes(await starts)).toEqual(['done', 'done', 'not-confirmed']);
    expect(outcomes(await pause)).toEqual(['done', 'done', 'refused']);
    const states = [...server.states.values()].map(({ session }) => session.runner_state);
    expect(states).toEqual(['OPERATOR_PAUSED', 'OPERATOR_PAUSED', 'CREATED']);
    source.dispose();
  });

  it('without a stream and without the state nothing is sent; Repeat is the same command again', async () => {
    const server = backend('OPERATOR_PAUSED');
    server.states.get(ids[0])!.session.runner_state = 'CREATED';
    const source = await opened(server, false);
    server.control.silent = (line) => line.endsWith('diagnostics');
    const play = watched(source.play());
    await vi.advanceTimersByTimeAsync(10_100);
    expect(outcomes(play.value!)).toEqual(ids.map(() => 'not-confirmed'));
    expect(sent(server.take())).toEqual([]);
    server.control.silent = () => false;
    // Play starts what has not begun and leaves the others, and so does its repetition.
    const again = await source.retry();
    expect(sent(server.take())).toEqual(['A start']);
    expect(again.map((line) => line.vehicleId)).toEqual([ids[0]]);
    source.dispose();
  });

  it('a start: not confirmed after 10 s, the run is shown, Repeat starts that vehicle', async () => {
    const server = backend('CREATED');
    server.control.silent = (line) => line === 'C start';
    const source = createLiveSource({ baseUrl: base, fetchImpl: server.fetchImpl });
    const starts = watched(source.startComparison());
    await vi.advanceTimersByTimeAsync(10_100);
    expect(outcomes(starts.value!)).toEqual(['done', 'done', 'not-confirmed']);
    expect(source.getState().vehicles).toHaveLength(3);
    server.control.silent = () => false;
    server.take();
    expect(outcomes(await source.retry())).toEqual(['done', 'done', 'done']);
    expect(server.take().filter((line) => line.endsWith('start'))).toEqual(['C start']);
    source.dispose();
  });

  for (const by of ['the timer', '"Try again"']) {
    it(`the run is created, then the connection is gone: the page says so, and ${by} brings the run`, async () => {
      const server = backend('CREATED');
      server.control.broken = (line) => line !== 'create';
      const source = createLiveSource({ baseUrl: base, fetchImpl: server.fetchImpl });
      await source.startComparison();
      expect(source.getState().status).toBe('error');
      expect(source.getState().error).toBe('The backend could not be reached. Trying again.');
      expect(source.getState().runIds).toEqual(ids);
      server.take();
      server.control.broken = () => false;
      if (by === 'the timer') await vi.advanceTimersByTimeAsync(1_500);
      else await source.retry();
      expect(source.getState().status).toBe('ready');
      expect(source.getState().vehicles).toHaveLength(3);
      await vi.advanceTimersByTimeAsync(100);
      const asked = server.take();
      expect(asked.filter((line) => line.endsWith('stream'))).toEqual(all('stream'));
      expect(asked.filter((line) => line === 'create')).toEqual([]);
      // The timer only reads; the results still offer to repeat the three starts.
      expect(asked.filter((line) => line.endsWith('start'))).toEqual(
        by === 'the timer' ? [] : all('start'),
      );
      source.dispose();
    });
  }

  it('a creation: like a broken connection after 10 s, then again with the same key', async () => {
    const server = backend('CREATED');
    server.control.silent = (line) => line === 'create';
    const source = createLiveSource({ baseUrl: base, fetchImpl: server.fetchImpl });
    void source.startComparison();
    await vi.advanceTimersByTimeAsync(9_900);
    expect(source.getState().status).toBe('loading');
    await vi.advanceTimersByTimeAsync(200);
    expect(source.getState().status).toBe('error');
    expect(source.getState().error).toContain('Trying again');
    server.control.silent = () => false;
    await vi.advanceTimersByTimeAsync(3_000);
    expect(source.getState().vehicles).toHaveLength(3);
    expect(server.keys).toHaveLength(2);
    expect(server.keys[0]).toBe(server.keys[1]);
    source.dispose();
  });

  it('a creation beside an open run: after 10 s nobody knows, the run stays, nothing is sent alone', async () => {
    const server = backend('RUNNING');
    const source = await opened(server);
    server.control.silent = (line) => line === 'create';
    void source.startComparison();
    await vi.advanceTimersByTimeAsync(10_100);
    expect(source.getState().notice).toContain(PERHAPS);
    expect(source.getState().notice).not.toContain('No new run was created.');
    expect(source.getState().runIds).toEqual(ids);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(server.keys).toHaveLength(1);
    // the words promise the same request
    server.control.silent = () => false;
    await source.startComparison();
    expect(server.keys).toHaveLength(2);
    expect(server.keys[0]).toBe(server.keys[1]);
    expect(source.getState().notice).toBeNull();
    source.dispose();
  });

  it('a stream that does not open: reconnecting after 10 s, not live', async () => {
    const server = backend('RUNNING');
    server.control.silent = (line) => line.endsWith('stream');
    const source = await opened(server);
    const links = new Set<string>();
    source.subscribe(() => links.add(source.getState().link));
    await vi.advanceTimersByTimeAsync(10_100);
    expect([...links]).toContain('reconnecting');
    source.dispose();
  });
});
