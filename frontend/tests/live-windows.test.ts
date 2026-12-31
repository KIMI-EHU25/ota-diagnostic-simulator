import { describe, expect, it, vi } from 'vitest';
import rawStreams from './fixtures/live/live-streams.json';
import { createLiveSource } from '@/source/live';
import type { BrowserWindow } from '@/source/live/windows';

/**
 * Several windows of one browser.  They share the lock manager and the backend; the backend
 * counts the streams that are open, and sends what it stored after the asked position.
 */
interface Message {
  event: string | null;
  data: unknown;
}
interface Snapshot {
  last_event_id: number;
  evaluated_sim_ms: number;
  session: { runner_state: string };
}
interface Stored {
  event_id: number;
  sample: { source_sequence: number } | null;
}
const base = 'http://live.test/api/v1';
const bundles = (
  rawStreams as unknown as {
    scenarios: { name: string; session_id: string; messages: Message[] }[];
  }
).scenarios.filter((s) => s.name.startsWith('bundle '));
const ids = bundles.map((s) => s.session_id);
const of = <T>(id: string, kind: string): T[] =>
  bundles[ids.indexOf(id)].messages.filter((m) => m.event === kind).map((m) => m.data as T);
/** The last stored state of a session at a time of the run. */
const stateAt = (id: string, seconds: number): Snapshot =>
  of<Snapshot>(id, 'state')
    .filter((s) => s.evaluated_sim_ms <= seconds * 1000)
    .at(-1)!;
const reportsOf = (id: string, upTo: number) =>
  of<Stored>(id, 'session_event')
    .filter((e) => e.event_id <= upTo && e.sample !== null)
    .map((e) => e.sample!.source_sequence);
const later = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

/** The rules of the Web Locks API that count here: one holder, a queue, steal, ask and signal. */
function lockManager() {
  interface Held {
    lose: (reason: unknown) => void;
  }
  const held = new Map<string, Held>();
  const queue = new Map<string, (() => void)[]>();
  const waiting = (name: string) => queue.get(name) ?? [];
  function request(
    name: string,
    options: { steal?: boolean; ifAvailable?: boolean; signal?: AbortSignal },
    callback: (lock: { name: string } | null) => Promise<unknown>,
  ): Promise<unknown> {
    return new Promise((resolve, reject) => {
      const grant = () => {
        const mine: Held = { lose: reject };
        held.set(name, mine);
        void callback({ name })
          .then(resolve, reject)
          .finally(() => {
            if (held.get(name) !== mine) return;
            held.delete(name);
            waiting(name).shift()?.();
          });
      };
      if (options.steal) {
        held.get(name)?.lose(new DOMException('taken', 'AbortError'));
        grant();
      } else if (options.ifAvailable && held.has(name)) {
        void callback(null).then(resolve, reject);
      } else if (held.has(name)) {
        queue.set(name, [...waiting(name), grant]);
        options.signal?.addEventListener('abort', () => {
          queue.set(
            name,
            waiting(name).filter((other) => other !== grant),
          );
          reject(new DOMException('not waiting', 'AbortError'));
        });
      } else {
        grant();
      }
    });
  }
  const query = () => Promise.resolve({ held: [...held.keys()].map((name) => ({ name })) });
  return { request, query } as unknown as NonNullable<BrowserWindow['locks']>;
}

function backend(simSeconds: number) {
  const log: string[] = [];
  const open = new Set<(message: Message) => void>();
  const breakers = new Map<string, () => void>();
  const control = {
    most: 0,
    away: false,
    quiet: false,
    restarted: false,
    /** While it is there, every reading of a state waits for it. */
    slow: null as Promise<void> | null,
  };
  let now = simSeconds;
  const paused = new Set<string>();
  const stateOf = (id: string): Snapshot => {
    const copy = structuredClone(stateAt(id, now));
    if (paused.has(id) && copy.session.runner_state === 'RUNNING')
      copy.session.runner_state = 'OPERATOR_PAUSED';
    if (control.restarted) copy.session.runner_state = 'RESTART_PAUSED';
    return copy;
  };
  const eventsOf = (id: string, after: number): Stored[] =>
    of<Stored>(id, 'session_event').filter(
      (e) => e.event_id > after && e.event_id <= stateOf(id).last_event_id,
    );
  const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = new URL(String(input));
    const [, id, verb] = url.pathname.replace('/api/v1/', '').split('/');
    const after = Number(url.searchParams.get('after') ?? url.searchParams.get('after_event_id'));
    log.push(`${init?.method ?? 'GET'} ${verb}${verb === 'stream' ? ` after ${after}` : ''}`);
    if (control.away) throw new TypeError('away');
    if (!ids.includes(id)) return json(404, { message: 'no such session' });
    if (verb === 'diagnostics') {
      await control.slow;
      return json(200, stateOf(id));
    }
    if (verb === 'report')
      return new Response(`{"id":"${id}","cutoff_sim_ms":0,"download_started_sim_ms":0}`);
    if (verb === 'events') return json(200, { items: eventsOf(id, after) });
    if (verb === 'pause') paused.add(id);
    if (verb === 'resume') paused.delete(id);
    // The real server answers a command with the vehicle and its state.
    if (verb !== 'stream') return json(200, { id, runner_state: stateOf(id).session.runner_state });
    let sent = after;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        const send = (message: Message) =>
          controller.enqueue(
            new TextEncoder().encode(
              `event: ${message.event}\ndata: ${JSON.stringify(message.data)}\n\n`,
            ),
          );
        const news = () => {
          for (const event of eventsOf(id, sent)) {
            send({ event: 'session_event', data: event });
            sent = event.event_id;
          }
          send({ event: 'state', data: stateOf(id) });
        };
        open.add(news);
        control.most = Math.max(control.most, open.size);
        if (!control.quiet) news();
        const end = () => {
          if (open.delete(news)) controller.error(new DOMException('aborted', 'AbortError'));
        };
        init?.signal?.addEventListener('abort', end);
        breakers.set(id, end);
      },
    });
    return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
  }) as typeof fetch;
  return {
    fetchImpl,
    control,
    log,
    open,
    take: () => log.splice(0),
    /** The connection of one vehicle breaks. */
    cut: (id: string) => breakers.get(id)!(),
    /** The run goes on; everyone who listens hears of it. */
    at(seconds: number) {
      now = seconds;
      for (const news of [...open]) news({ event: null, data: null });
    },
  };
}
type Backend = ReturnType<typeof backend>;

function browserWindow(locks: BrowserWindow['locks'], visible = true) {
  let on: Parameters<BrowserWindow['watch']>[0] | null = null;
  return {
    hide() {
      visible = false;
      on?.hidden();
    },
    show() {
      visible = true;
      on?.shown();
    },
    use: () => on?.used(),
    browserWindow: {
      locks,
      visible: () => visible,
      watch(handlers) {
        on = handlers;
        return () => {
          on = null;
        };
      },
      save: () => undefined,
    } satisfies BrowserWindow,
  };
}

async function openRun(
  server: Backend,
  locks: BrowserWindow['locks'],
  visible = true,
  sessionIds: readonly string[] = ids,
) {
  const view = browserWindow(locks, visible);
  const source = createLiveSource({
    baseUrl: base,
    fetchImpl: server.fetchImpl,
    sessionIds,
    browserWindow: view.browserWindow,
  });
  await source.startComparison();
  return { ...view, source, link: () => source.getState().link };
}
const streams = (log: string[]) => log.filter((line) => line.includes('stream'));
const reports = (source: Awaited<ReturnType<typeof openRun>>['source']) =>
  source
    .getState()
    .vehicles.map((vehicle) =>
      vehicle.reports.map((report) => report.source_sequence).filter((n) => n !== null),
    );

describe('one window of the browser has the streams', () => {
  it('the window opened last has them, the one before says so, and never six are open', async () => {
    const server = backend(100);
    const locks = lockManager();
    const first = await openRun(server, locks);
    await vi.waitFor(() => expect(server.open.size).toBe(3));
    const second = await openRun(server, locks);
    await vi.waitFor(() => expect(first.link()).toBe('elsewhere'));
    const third = await openRun(server, locks);
    await vi.waitFor(() => expect(second.link()).toBe('elsewhere'));
    await vi.waitFor(() => expect(server.open.size).toBe(3));
    expect([first.link(), second.link(), third.link()]).toEqual(['elsewhere', 'elsewhere', 'live']);
    expect(server.control.most).toBe(3);
    for (const { source } of [first, second, third]) source.dispose();
    await vi.waitFor(() => expect(server.open.size).toBe(0));
  });

  it('"Continue here" moves the streams, using the window does not', async () => {
    const server = backend(100);
    const locks = lockManager();
    const first = await openRun(server, locks);
    const second = await openRun(server, locks);
    await vi.waitFor(() => expect(first.link()).toBe('elsewhere'));
    first.use();
    await later(700);
    expect([first.link(), second.link()]).toEqual(['elsewhere', 'live']);
    first.source.continueHere();
    await vi.waitFor(() => expect(second.link()).toBe('elsewhere'));
    await vi.waitFor(() => expect(first.link()).toBe('live'));
    expect(server.control.most).toBe(3);
    first.source.dispose();
    second.source.dispose();
  });

  it('a command in a window without streams reads the state before and after, and takes nothing', async () => {
    const server = backend(100);
    const locks = lockManager();
    const first = await openRun(server, locks);
    const second = await openRun(server, locks);
    await vi.waitFor(() => expect(first.link()).toBe('elsewhere'));
    await vi.waitFor(() => expect(server.open.size).toBe(3));
    server.at(300);
    server.take();
    const lines = await first.source.pause();
    expect(lines.map((line) => line.outcome)).toEqual(['done', 'done', 'done']);
    const reads = Array.from({ length: 3 }, () => 'GET diagnostics');
    expect(server.take()).toEqual([...reads, 'POST pause', 'POST pause', 'POST pause', ...reads]);
    expect(first.source.getState().paused).toBe(true);
    expect(first.source.getState().positionMs).toBeGreaterThan(200_000);
    expect([first.link(), second.link()]).toEqual(['elsewhere', 'live']);
    // what was read is old again at the next command: the other window has gone on meanwhile
    server.at(300);
    await vi.waitFor(() => expect(second.source.getState().paused).toBe(true));
    await second.source.play();
    server.take();
    expect((await first.source.pause()).map((line) => line.outcome)).toEqual(ids.map(() => 'done'));
    expect(server.take().slice(0, 3)).toEqual(reads);
    first.source.dispose();
    second.source.dispose();
  });

  it('a report can be saved from a window without streams, and takes nothing', async () => {
    const server = backend(100);
    const locks = lockManager();
    const first = await openRun(server, locks);
    const second = await openRun(server, locks);
    await vi.waitFor(() => expect(first.link()).toBe('elsewhere'));
    await vi.waitFor(() => expect(server.open.size).toBe(3));
    server.take();
    expect((await first.source.saveReport!(ids[1], 'json'))[0].outcome).toBe('done');
    expect(server.take()).toEqual(['GET report']);
    expect([first.link(), second.link()]).toEqual(['elsewhere', 'live']);
    first.source.dispose();
    second.source.dispose();
  });

  it('after the window with the streams is closed, another takes over when it is used', async () => {
    const server = backend(100);
    const locks = lockManager();
    const first = await openRun(server, locks);
    const second = await openRun(server, locks);
    await vi.waitFor(() => expect(first.link()).toBe('elsewhere'));
    second.source.dispose();
    await vi.waitFor(() => expect(server.open.size).toBe(0));
    expect(first.link()).toBe('elsewhere');
    first.use();
    first.use();
    await vi.waitFor(() => expect(first.link()).toBe('live'));
    expect(server.open.size).toBe(3);
    first.source.dispose();
  });

  it('a window that was only used never takes them from one that got them while it was reading', async () => {
    const server = backend(100);
    const locks = lockManager();
    const first = await openRun(server, locks);
    const second = await openRun(server, locks);
    await vi.waitFor(() => expect(first.link()).toBe('elsewhere'));
    second.source.dispose();
    await vi.waitFor(() => expect(server.open.size).toBe(0));
    // Nobody has the streams when the first window is used, and its reading takes long.
    let answer = () => undefined as void;
    server.control.slow = new Promise((resolve) => (answer = () => resolve()));
    server.take();
    first.use();
    await vi.waitFor(() => expect(server.take()).toContain('GET diagnostics'));
    const other = backend(100);
    const third = await openRun(other, locks);
    await vi.waitFor(() => expect(third.link()).toBe('live'));
    answer();
    await vi.waitFor(() => expect(first.link()).not.toBe('reconnecting'));
    expect([first.link(), third.link()]).toEqual(['elsewhere', 'live']);
    expect([server.open.size, other.open.size]).toEqual([0, 3]);
    // Its button is there again, and that one does take them.
    server.control.slow = null;
    first.source.continueHere();
    await vi.waitFor(() => expect(first.link()).toBe('live'));
    await vi.waitFor(() => expect(third.link()).toBe('elsewhere'));
    first.source.dispose();
    third.source.dispose();
  });

  it('a run that has ended is read to its end without a stream and takes them from nobody', async () => {
    const running = backend(100);
    const ended = backend(2000);
    const locks = lockManager();
    const first = await openRun(running, locks);
    await vi.waitFor(() => expect(running.open.size).toBe(3));
    const second = await openRun(ended, locks);
    await vi.waitFor(() => expect(second.link()).toBe('ended'));
    expect(reports(second.source)).toEqual(ids.map((id) => reportsOf(id, 1000)));
    expect(streams(ended.log)).toEqual([]);
    expect(first.link()).toBe('live');
    expect(running.open.size).toBe(3);
    first.source.dispose();
    second.source.dispose();
  });

  it('a run that does not exist takes them from nobody', async () => {
    const server = backend(100);
    const locks = lockManager();
    const first = await openRun(server, locks);
    await vi.waitFor(() => expect(server.open.size).toBe(3));
    const missing = [1, 2, 3].map((n) => `00000000-0000-4000-8000-00000000000${n}`);
    const second = await openRun(server, locks, true, missing);
    expect(second.source.getState().error).toContain('does not exist');
    await later(30);
    expect(first.link()).toBe('live');
    first.source.dispose();
    second.source.dispose();
  });

  it('a window without streams learns from a command that its run has ended', async () => {
    const server = backend(100);
    const locks = lockManager();
    const first = await openRun(server, locks);
    const second = await openRun(backend(100), locks);
    await vi.waitFor(() => expect(first.link()).toBe('elsewhere'));
    server.at(2000);
    server.take();
    expect((await first.source.pause()).map((line) => line.reason)).toEqual(
      ids.map(() => 'does not run'),
    );
    await vi.waitFor(() => expect(first.link()).toBe('ended'));
    expect(streams(server.take())).toEqual([]);
    expect(second.link()).toBe('live');
    first.source.dispose();
    second.source.dispose();
  });

  for (const [name, locks] of [
    ['has no locks', null],
    [
      'refuses its locks',
      {
        request: () => Promise.reject(new DOMException('denied', 'SecurityError')),
        query: () => Promise.reject(new DOMException('denied', 'SecurityError')),
      } as unknown as BrowserWindow['locks'],
    ],
  ] as const) {
    it(`a browser that ${name}: the window follows its run, a hidden one does not`, async () => {
      const server = backend(100);
      const only = await openRun(server, locks);
      await vi.waitFor(() => expect(server.open.size).toBe(3));
      expect(only.link()).toBe('live');
      only.hide();
      await vi.waitFor(() => expect(server.open.size).toBe(0));
      only.show();
      await vi.waitFor(() => expect(server.open.size).toBe(3));
      only.source.dispose();
      await vi.waitFor(() => expect(server.open.size).toBe(0));
    });
  }
});

describe('a hidden window has no streams', () => {
  it('opened in the background it reads the state only, and follows when it is shown', async () => {
    const server = backend(100);
    const only = await openRun(server, lockManager(), false);
    expect(only.source.getState().vehicles).toHaveLength(3);
    await later(30);
    expect(streams(server.take())).toEqual([]);
    only.show();
    await vi.waitFor(() => expect(only.link()).toBe('live'));
    expect(server.open.size).toBe(3);
    only.source.dispose();
  });

  it('hidden it closes all three; shown it reads the state, then goes on from its own position', async () => {
    const server = backend(100);
    const only = await openRun(server, lockManager());
    await vi.waitFor(() => expect(only.link()).toBe('live'));
    await vi.waitFor(() => expect(reports(only.source)[0].length).toBeGreaterThan(3));
    const seen = ids.map((id) => stateAt(id, 100).last_event_id);
    only.hide();
    await vi.waitFor(() => expect(server.open.size).toBe(0));
    expect(only.link()).toBe('reconnecting');
    server.at(680);
    server.take();
    only.show();
    await vi.waitFor(() => expect(only.link()).toBe('live'));
    const asked = server.take();
    expect(asked.slice(0, 3)).toEqual(Array.from({ length: 3 }, () => 'GET diagnostics'));
    expect(asked.slice(3).sort()).toEqual(seen.map((n) => `GET stream after ${n}`).sort());
    expect(reports(only.source)).toEqual(
      ids.map((id) => reportsOf(id, stateAt(id, 680).last_event_id)),
    );
    only.source.dispose();
  });

  for (const [restarted, link] of [
    [false, 'live'],
    [true, 'restart-paused'],
  ] as const) {
    it(`until the stream has caught up the values are marked as not current, then ${link}`, async () => {
      const server = backend(100);
      const only = await openRun(server, lockManager());
      await vi.waitFor(() => expect(server.open.size).toBe(3));
      only.hide();
      server.control.quiet = true;
      server.control.restarted = restarted;
      server.at(300);
      only.show();
      await vi.waitFor(() => expect(server.open.size).toBe(3));
      // the state is read and on the page, the events since then are not here yet
      expect(only.source.getState().positionMs).toBeGreaterThan(200_000);
      expect(only.link()).toBe('reconnecting');
      server.at(300);
      await vi.waitFor(() => expect(only.link()).toBe(link));
      only.source.dispose();
    });
  }

  it('a run that ended meanwhile is read to its end, each event once, without a stream', async () => {
    const server = backend(100);
    const locks = lockManager();
    const only = await openRun(server, locks);
    await vi.waitFor(() => expect(only.link()).toBe('live'));
    only.hide();
    const other = await openRun(backend(100), locks);
    await vi.waitFor(() => expect(other.link()).toBe('live'));
    server.at(2000);
    server.take();
    only.show();
    await vi.waitFor(() => expect(only.link()).toBe('ended'));
    expect(streams(server.take())).toEqual([]);
    expect(reports(only.source)).toEqual(ids.map((id) => reportsOf(id, 1000)));
    expect(other.link()).toBe('live');
    only.source.dispose();
    other.source.dispose();
  });

  it('a run that was replaced hears nothing of its window any more', async () => {
    const server = backend(100);
    const only = await openRun(server, lockManager());
    only.hide();
    only.source.dispose();
    server.take();
    only.show();
    await later(30);
    expect(server.take()).toEqual([]);
  });

  it('shown while the backend is away it goes on by itself when the backend is back', async () => {
    const server = backend(100);
    const only = await openRun(server, lockManager());
    await vi.waitFor(() => expect(only.link()).toBe('live'));
    only.hide();
    server.control.away = true;
    only.show();
    await later(100);
    expect(only.link()).toBe('reconnecting');
    server.control.away = false;
    await vi.waitFor(() => expect(only.link()).toBe('live'), { timeout: 4000 });
    only.source.dispose();
  });
});

describe('the clock time of the last update', () => {
  const at = (source: Awaited<ReturnType<typeof openRun>>['source']) =>
    source.getState().lastMessageAt!;

  it('is the time of the last message, not a clock that runs on its own', async () => {
    const server = backend(100);
    const only = await openRun(server, null);
    await vi.waitFor(() => expect(server.open.size).toBe(3));
    await later(20);
    const quiet = at(only.source);
    expect(Math.abs(Date.now() - quiet)).toBeLessThan(500);
    await later(60);
    expect(at(only.source)).toBe(quiet);
    server.at(110);
    await vi.waitFor(() => expect(at(only.source)).toBeGreaterThan(quiet));
    only.source.dispose();
  });

  it('stands still while one vehicle is not heard of, although the others are', async () => {
    const server = backend(100);
    const only = await openRun(server, null);
    await vi.waitFor(() => expect(server.open.size).toBe(3));
    await later(20);
    server.control.away = true;
    server.cut(ids[1]);
    await vi.waitFor(() => expect(only.link()).toBe('reconnecting'));
    const stopped = at(only.source);
    await later(30);
    server.at(200);
    await later(30);
    expect(only.source.getState().vehiclePositionMs).not.toEqual({});
    expect(at(only.source)).toBe(stopped);
    only.source.dispose();
  });

  it('in a window without streams it is the time of the last reading', async () => {
    const server = backend(100);
    const locks = lockManager();
    const first = await openRun(server, locks);
    const second = await openRun(server, locks);
    await vi.waitFor(() => expect(first.link()).toBe('elsewhere'));
    const before = at(first.source);
    await later(30);
    server.at(120);
    await later(10);
    expect(at(first.source)).toBe(before);
    await first.source.setSpeed(120);
    expect(at(first.source)).toBeGreaterThan(before);
    first.source.dispose();
    second.source.dispose();
  });
});

describe('the remaining transfer', () => {
  it('is the estimate of the server, and unknown where the server has none', async () => {
    const at = async (seconds: number) => {
      const only = await openRun(backend(seconds), null);
      const { remainingMs, vehicles } = only.source.getState();
      only.source.dispose();
      return vehicles.map((vehicle) => remainingMs![vehicle.vehicle.synthetic_code]);
    };
    expect(await at(10)).toEqual([null, null, null]);
    expect(await at(114)).toEqual([730_000, 730_000, 730_000]);
    const stop = await at(640);
    expect(stop.map((value) => value === null)).toEqual([true, false, true]);
    expect(stop[1]).toBeGreaterThan(190_000);
    expect(stop[1]).toBeLessThan(215_000);
  });
});
