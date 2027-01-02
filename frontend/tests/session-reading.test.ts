import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createOverview, createSessionPage } from '@/source/live';
import { AGAIN_MS } from '@/source/live/reading';
import { readOverview } from '@/source/live/overview';
import { overview, session } from './support/sessions';

/** A backend whose answers the test gives, and a window that it shows and hides. */
function setUp(first: () => Response | Promise<Response>) {
  const asked: string[] = [];
  const backend = { answer: first };
  let visible = true;
  let on: { shown: () => void; hidden: () => void } | null = null;
  const options = {
    fetchImpl: (async (url: RequestInfo | URL, init?: RequestInit) => {
      asked.push(String(url));
      init?.signal?.throwIfAborted();
      return backend.answer();
    }) as typeof fetch,
    browserWindow: {
      visible: () => visible,
      watch: (handlers: NonNullable<typeof on>) => {
        on = handlers;
        return () => (on = null);
      },
    },
  };
  return {
    asked,
    backend,
    options,
    show: (now: boolean) => {
      visible = now;
      if (now) on?.shown();
      else on?.hidden();
    },
    watched: () => on !== null,
  };
}
const ok = (body: unknown) => new Response(JSON.stringify(body));
const running = (count: number) =>
  overview({
    sessions: { ...overview().sessions, total: 7 + count, running: count },
  });

beforeEach(() => void vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] }));
afterEach(() => void vi.useRealTimers());

describe('when a page looks again', () => {
  it('every five seconds while a session runs, and not after the last one has ended', async () => {
    const { asked, backend, options } = setUp(() => ok(running(1)));
    const reading = createOverview(options);
    await reading.read();
    expect(asked).toEqual(['/api/v1/overview']);
    await vi.advanceTimersByTimeAsync(AGAIN_MS - 1);
    expect(asked).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(asked).toHaveLength(2);
    backend.answer = () => ok(overview());
    await vi.advanceTimersByTimeAsync(AGAIN_MS);
    expect(asked).toHaveLength(3);
    await vi.advanceTimersByTimeAsync(20 * AGAIN_MS);
    expect(asked).toHaveLength(3);
    reading.dispose();
  });

  it('a hidden window asks nothing, and a shown one asks at once', async () => {
    const { asked, options, show } = setUp(() => ok(running(1)));
    const reading = createOverview(options);
    await reading.read();
    show(false);
    await vi.advanceTimersByTimeAsync(10 * AGAIN_MS);
    expect(asked).toHaveLength(1);
    show(true);
    expect(asked).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(AGAIN_MS);
    expect(asked).toHaveLength(3);
    reading.dispose();
  });

  it('an answer that comes while the window is hidden does not start it again', async () => {
    let give = (_: Response) => undefined as void;
    const { asked, options, show } = setUp(() => new Promise((resolve) => (give = resolve)));
    const reading = createOverview(options);
    void reading.read();
    show(false);
    give(ok(running(1)));
    await vi.advanceTimersByTimeAsync(10 * AGAIN_MS);
    expect(asked).toHaveLength(1);
    expect(reading.getState().data!.groups.running).toBe(1);
    reading.dispose();
  });

  it('who asks while a question is under way gets the same answer', async () => {
    const { asked, options } = setUp(() => ok(overview()));
    const reading = createOverview(options);
    await Promise.all([reading.read(), reading.read()]);
    expect(asked).toHaveLength(1);
    await reading.read();
    expect(asked).toHaveLength(2);
    reading.dispose();
  });

  it('a page that was left asks nothing more and hears of nothing', async () => {
    const { asked, options, watched } = setUp(() => ok(running(1)));
    const reading = createOverview(options);
    const heard = vi.fn();
    await reading.read();
    reading.subscribe(heard);
    reading.dispose();
    await vi.advanceTimersByTimeAsync(10 * AGAIN_MS);
    await reading.read();
    expect(asked).toHaveLength(1);
    expect(heard).not.toHaveBeenCalled();
    expect(watched()).toBe(false);
  });
});

describe('when nothing new comes', () => {
  it('the old numbers stay with the time they are from, and it goes on by itself', async () => {
    const { asked, backend, options } = setUp(() => ok(overview()));
    const reading = createOverview(options);
    await reading.read();
    const { data, readAt } = reading.getState();
    backend.answer = () => Promise.reject(new TypeError('away'));
    await reading.read();
    expect(reading.getState()).toMatchObject({ data, readAt, problem: { kind: 'offline' } });
    backend.answer = () => ok(overview({ vehicles: 9 }));
    await vi.advanceTimersByTimeAsync(AGAIN_MS);
    expect(asked).toHaveLength(3);
    expect(reading.getState()).toMatchObject({ data: { vehicles: 9 }, problem: null });
    expect(reading.getState().readAt).not.toEqual(readAt);
    reading.dispose();
  });

  const noDatabase = () =>
    new Response('{"message":"The database is unavailable."}', { status: 503 });
  const unavailable = { kind: 'refused', words: 'The database is unavailable.', status: 503 };

  it('opened while the database is away, it comes by itself as soon as it can', async () => {
    const { asked, backend, options } = setUp(noDatabase);
    const reading = createOverview(options);
    await reading.read();
    await vi.advanceTimersByTimeAsync(2 * AGAIN_MS);
    expect(asked).toHaveLength(3);
    expect(reading.getState()).toMatchObject({ data: null, problem: unavailable });
    backend.answer = () => ok(overview());
    await vi.advanceTimersByTimeAsync(AGAIN_MS);
    expect(reading.getState()).toMatchObject({ data: { vehicles: 6 }, problem: null });
    await vi.advanceTimersByTimeAsync(20 * AGAIN_MS);
    expect(asked).toHaveLength(4);
    reading.dispose();
  });

  it('the database goes away when all sessions have ended: it comes back by itself', async () => {
    const { asked, backend, options } = setUp(() => ok(overview()));
    const reading = createOverview(options);
    await reading.read();
    const { data, readAt } = reading.getState();
    backend.answer = noDatabase;
    await reading.read();
    expect(reading.getState()).toMatchObject({ data, readAt, problem: unavailable });
    backend.answer = () => ok(overview({ vehicles: 9 }));
    await vi.advanceTimersByTimeAsync(AGAIN_MS);
    expect(asked).toHaveLength(3);
    expect(reading.getState()).toMatchObject({ data: { vehicles: 9 }, problem: null });
    reading.dispose();
  });

  it('a refusal that stays the same is not asked for again', async () => {
    const { asked, options } = setUp(() => new Response('{"message":"No."}', { status: 422 }));
    const reading = createSessionPage('odd', options);
    await reading.read();
    await vi.advanceTimersByTimeAsync(20 * AGAIN_MS);
    expect(asked).toHaveLength(1);
    reading.dispose();
  });

  it.each([
    ['a gateway without a backend', () => new Response('', { status: 502 }), 'offline'],
    ['a refusal in the words of the server', noDatabase, 'refused'],
    ['a sign-in page', () => new Response('<html>'), 'offline'],
    ['an answer without a field', () => ok(overview({ durations: undefined })), 'refused'],
  ])('%s', async (_, answer, kind) => {
    const { options } = setUp(answer);
    const reading = createOverview(options);
    await reading.read();
    expect(reading.getState()).toMatchObject({ data: null, readAt: null, problem: { kind } });
    if (kind === 'refused') expect(reading.getState().problem!.words).toMatch(/^The .*\.$/);
    reading.dispose();
  });
});

describe('what an answer must have', () => {
  it('no share without a denominator, and none missing with one', () => {
    const rates = (denominator: number, completed: string | null, failed = completed) =>
      overview({ rates: { denominator, completed_pct: completed, failed_pct: failed } });
    expect(readOverview(rates(0, null)).rates.completed).toBeNull();
    expect(readOverview(rates(4, '0.0')).rates.completed).toBe('0.0');
    for (const one of [rates(0, '0.0', null), rates(0, null, '0.0')])
      expect(() => readOverview(one)).toThrow();
    for (const one of [rates(4, null, '0.0'), rates(4, '0.0', null)])
      expect(() => readOverview(one)).toThrow();
    for (const odd of ['7', '100.1', '5.25', '-1.0'])
      expect(() => readOverview(rates(4, odd))).toThrow();
  });

  it('a state, an outcome or a severity that the page does not know is refused', () => {
    for (const odd of [{ runner_state: 'LOST' }, { observed_outcome: 'GOOD' }, { sim_ms: -1 }])
      expect(() => readOverview(overview({ recent: [session(1, odd)] }))).toThrow();
  });
});

describe('a page of the history', () => {
  it('asks with the cursor as it is, and gives the next one', async () => {
    const { asked, options } = setUp(() => ok({ items: [session(3)], next_cursor: 'abc_-' }));
    const reading = createSessionPage('eyJ+/=', options);
    await reading.read();
    expect(asked).toEqual(['/api/v1/sessions?limit=25&cursor=eyJ%2B%2F%3D']);
    expect(reading.getState().data).toMatchObject({
      next: 'abc_-',
      rows: [{ code: 'SYN-VEHICLE3' }],
    });
    reading.dispose();
  });
});
