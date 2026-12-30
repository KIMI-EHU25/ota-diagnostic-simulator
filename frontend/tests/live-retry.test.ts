import { describe, expect, it, vi } from 'vitest';
import rawStreams from './fixtures/live/live-streams.json';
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
const barrier = bundles.map(barrierOf);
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

const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));
const missing = [1, 2, 3].map((n) => `00000000-0000-4000-8000-00000000000${n}`);
const creations = (w: { calls: string[] }) =>
  w.calls.filter((c) => c === 'POST /comparisons/50').length;
const sentSince = (w: { calls: string[] }, at: number) =>
  w.calls.slice(at).filter((c) => !c.startsWith('GET'));
const withRunner = (runner: string) =>
  barrier.map((snapshot) => {
    const copy = structuredClone(snapshot);
    (copy.session as Record<string, unknown>).runner_state = runner;
    return copy;
  });
async function opened(w: ReturnType<typeof world>) {
  const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: ids });
  await source.startComparison();
  await vi.waitFor(() => expect(source.getState().vehicles.length).toBe(3));
  return source;
}

describe('who tries again, and what', () => {
  it('the first creation is tried again when the connection breaks', async () => {
    const w = world(barrier);
    let n = 0;
    const breaking = (async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith('/comparisons/50') && n++ === 0) throw new TypeError('reset');
      return w.fetchImpl(input, init);
    }) as typeof fetch;
    const source = createLiveSource({ baseUrl: base, fetchImpl: breaking });
    await source.play();
    await wait(4000);
    source.dispose();
    expect(n).toBe(2);
  }, 9000);

  it('nothing is sent by itself after a failed new run beside an open run', async () => {
    const w = world(withRunner('RUNNING'), {
      pauseResponses: { [ids[0]]: [json(503, { message: 'busy' })] },
    });
    const source = await opened(w);
    await source.pause();
    w.createReturns([json(503, { message: 'busy' })]);
    await source.startComparison();
    expect(source.getState().notice).toContain('busy');
    const at = w.calls.length;
    await wait(4000);
    source.dispose();
    expect(sentSince(w, at)).toEqual([]);
  }, 9000);

  it('Repeat beside a start that was not confirmed never creates a run', async () => {
    const snapshots = structuredClone(barrier);
    (snapshots[0].session as Record<string, unknown>).runner_state = 'CREATED';
    const w = world(snapshots);
    w.startResponses({ [ids[0]]: [json(502, { message: 'Bad gateway' })] });
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl });
    await source.play();
    w.createReturns([json(503, { message: 'busy' })]);
    await source.startComparison();
    const at = w.calls.length;
    await source.retry();
    source.dispose();
    expect(sentSince(w, at)).toEqual([`POST /sessions/${ids[0]}/start`]);
  });

  it('a refusal changes only the message, not the state of the open run', async () => {
    const snapshots = withRunner('RUNNING');
    const w = world(snapshots);
    let release: () => void = () => undefined;
    const slow = (async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith('/comparisons/50')) {
        await new Promise<void>((resolve) => {
          release = resolve;
        });
        return json(429, { message: 'Limit' });
      }
      return w.fetchImpl(input, init);
    }) as typeof fetch;
    const source = createLiveSource({ baseUrl: base, fetchImpl: slow, sessionIds: ids });
    await source.startComparison();
    const pending = source.startComparison();
    await wait(20);
    for (const s of snapshots)
      (s.session as Record<string, unknown>).runner_state = 'OPERATOR_PAUSED';
    await source.pause();
    expect(source.getState().paused).toBe(true);
    release();
    await pending;
    source.dispose();
    expect(source.getState().paused).toBe(true);
    expect(source.getState().notice).toContain('Limit');
  });

  it('Repeat changes the line of the asked vehicle only', async () => {
    const snapshots = withRunner('RUNNING');
    (snapshots[2].session as Record<string, unknown>).runner_state = 'FINISHED';
    const w = world(snapshots, {
      pauseResponses: { [ids[0]]: [json(503, { message: 'busy' })] },
    });
    const source = await opened(w);
    const first = await source.pause();
    expect(first.map((r) => r.outcome)).toEqual(['not-confirmed', 'done', 'refused']);
    const again = await source.retry();
    source.dispose();
    expect(again.map((r) => r.outcome)).toEqual(['done', 'done', 'refused']);
  });

  it('without a table the reason of the refusal is on the page', async () => {
    const w = world(barrier);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: missing });
    await source.startComparison();
    expect(source.getState().error).toContain('does not exist');
    w.createReturns([json(429, { message: 'Limit' })]);
    await source.startComparison();
    source.dispose();
    expect(source.getState().status).toBe('error');
    expect(source.getState().error).toContain('Limit');
  });

  it('without a table a new run that failed with 503 is tried again', async () => {
    const w = world(barrier);
    const source = createLiveSource({ baseUrl: base, fetchImpl: w.fetchImpl, sessionIds: missing });
    await source.startComparison();
    w.createReturns([json(503, { message: 'busy' })]);
    await source.startComparison();
    await wait(4000);
    source.dispose();
    expect(creations(w)).toBe(2);
    expect(w.keys[0]).toBe(w.keys[1]);
  }, 9000);

  it('the message goes with the next command that works, and can be closed', async () => {
    const w = world(withRunner('RUNNING'));
    const source = await opened(w);
    w.createReturns([json(429, { message: 'Limit' }), json(429, { message: 'Limit' })]);
    await source.startComparison();
    expect(source.getState().notice).toContain('Limit');
    await source.pause();
    expect(source.getState().notice).toBeNull();
    await source.startComparison();
    expect(source.getState().notice).toContain('Limit');
    source.dismissNotice!();
    expect(source.getState().notice).toBeNull();
    source.dispose();
    expect(creations(w)).toBe(2);
  });
});
