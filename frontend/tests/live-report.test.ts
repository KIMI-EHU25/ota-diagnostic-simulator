import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import rawStreams from './fixtures/live/live-streams.json';
import { createLiveSource } from '@/source/live';

/** Saving a report: which file, and what is said when there is none. */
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
const state = (id: string) =>
  bundles.find((s) => s.session_id === id)!.messages.find((m) => m.event === 'state')!.data as {
    session: { synthetic_code: string };
  };
const code = state(ids[0]).session.synthetic_code;

/** Both forms as the backend writes them; `null` before the download has begun. */
const asJson = (id: string, cutoff: number, began: number | null) =>
  `{"generated_at":"2026-12-30T09:29:43Z","content":{"session":{"id":"${id}"},"cutoff_event_id":41,"cutoff_sim_ms":${cutoff},"evidence":{"age_ms":0,"download_started_sim_ms":${began}}}}`;
const asHtml = (id: string, cutoff: number, began: number | null) =>
  `<p class="sub">cutoff event 41 at ${cutoff} ms</p><tr><td>session id</td><td>${id}</td></tr><tr><td>cutoff sim_ms</td><td>${cutoff}</td></tr><tr><td>download started sim_ms</td><td>${began ?? '—'}</td></tr>`;

function opened(report: (path: string) => Promise<Response> | Response) {
  const asked: string[] = [];
  const saved: { name: string; content: Blob }[] = [];
  const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const path = String(input).replace(base, '');
    const id = path.split('/')[2];
    if (path.includes('/report')) {
      asked.push(path);
      return report(path);
    }
    if ((init?.method ?? 'GET') !== 'GET') asked.push(`${init!.method} ${path.split('/')[3]}`);
    if (path.includes('/stream')) return new Response(new ReadableStream(), { status: 200 });
    return new Response(JSON.stringify(state(id)), { status: 200 });
  }) as typeof fetch;
  const source = createLiveSource({
    baseUrl: base,
    fetchImpl,
    sessionIds: ids,
    browserWindow: {
      locks: null,
      visible: () => true,
      watch: () => () => undefined,
      save: (name, content) => saved.push({ name, content }),
    },
  });
  return { source, asked, saved, ready: source.startComparison() };
}

describe('the report of one vehicle is saved as a file', () => {
  for (const [format, write, type] of [
    ['json', asJson, 'application/json'],
    ['html', asHtml, 'text/html'],
  ] as const) {
    it(`${format}: vehicle and moment are in the name, the content is what the server sent`, async () => {
      const text = write(ids[0], 640_000, 40_000);
      const run = opened(() => new Response(text));
      await run.ready;
      const lines = await run.source.saveReport!(ids[0], format);
      expect(run.asked).toEqual([`/sessions/${ids[0]}/report?format=${format}`]);
      expect(run.saved.map((file) => file.name)).toEqual([`ota-report-${code}-t600s.${format}`]);
      expect(await run.saved[0].content.text()).toBe(text);
      expect(run.saved[0].content.type).toBe(type);
      expect(lines).toEqual([
        {
          vehicleId: ids[0],
          outcome: 'done',
          reason: `saved as ota-report-${code}-t600s.${format}`,
        },
      ]);
      run.source.dispose();
    });

    it(`${format}: before the download began the name has no moment`, async () => {
      const run = opened(() => new Response(write(ids[0], 12_000, null)));
      await run.ready;
      await run.source.saveReport!(ids[0], format);
      expect(run.saved.map((file) => file.name)).toEqual([`ota-report-${code}.${format}`]);
      run.source.dispose();
    });
  }

  it('the report of another vehicle is not saved', async () => {
    const run = opened(() => new Response(asJson(ids[1], 640_000, 40_000)));
    await run.ready;
    const [line] = await run.source.saveReport!(ids[0], 'json');
    expect(line.outcome).toBe('refused');
    expect(run.saved).toEqual([]);
    run.source.dispose();
  });

  it('a sign-in page that repeats the address is not saved, although it names the vehicle', async () => {
    const page = `<!doctype html><h1>Sign in</h1><a href="/login?to=/api/v1/sessions/${ids[0]}/report">`;
    const run = opened(() => new Response(page));
    await run.ready;
    expect(await run.source.saveReport!(ids[0], 'html')).toEqual([
      {
        vehicleId: ids[0],
        outcome: 'refused',
        reason: 'The answer is not the report of this vehicle.',
      },
    ]);
    expect(run.saved).toEqual([]);
    run.source.dispose();
  });

  it('a refusal keeps the words of the server, and Repeat does not ask for it again', async () => {
    const run = opened(() => new Response('{"message":"Unknown id."}', { status: 404 }));
    await run.ready;
    expect(await run.source.saveReport!(ids[0], 'json')).toEqual([
      { vehicleId: ids[0], outcome: 'refused', reason: 'Unknown id.' },
    ]);
    await run.source.retry();
    expect(run.asked).toHaveLength(1);
    expect(run.saved).toEqual([]);
    run.source.dispose();
  });

  it('a 503 is not confirmed; Repeat asks for the same report again', async () => {
    const answers = [
      new Response('{"message":"busy"}', { status: 503 }),
      new Response(asHtml(ids[0], 640_000, 40_000)),
    ];
    const run = opened(() => answers.shift()!);
    await run.ready;
    expect((await run.source.saveReport!(ids[0], 'html'))[0]).toMatchObject({
      outcome: 'not-confirmed',
      reason: 'busy',
    });
    expect((await run.source.retry())[0].outcome).toBe('done');
    expect(run.asked).toEqual([0, 1].map(() => `/sessions/${ids[0]}/report?format=html`));
    expect(run.saved).toHaveLength(1);
    run.source.dispose();
  });

  it('a later command replaces the report that Repeat would ask for', async () => {
    const run = opened(() => new Response('{"message":"busy"}', { status: 503 }));
    await run.ready;
    await run.source.saveReport!(ids[0], 'html');
    await run.source.setSpeed(120);
    await run.source.retry();
    expect(run.asked.filter((line) => line.includes('report'))).toHaveLength(1);
    run.source.dispose();
  });
});

describe('a report without an answer', () => {
  beforeEach(() => void vi.useFakeTimers());
  afterEach(() => void vi.useRealTimers());

  it('is not confirmed after 10 s, and Repeat saves it', async () => {
    let silent = true;
    const run = opened(() =>
      silent ? new Promise(() => undefined) : new Response(asJson(ids[0], 640_000, 40_000)),
    );
    await run.ready;
    let line: { outcome: string; reason: string | null } | null = null;
    void run.source.saveReport!(ids[0], 'json').then((lines) => (line = lines[0]));
    await vi.advanceTimersByTimeAsync(9_900);
    expect(line).toBeNull();
    await vi.advanceTimersByTimeAsync(200);
    expect(line).toMatchObject({ outcome: 'not-confirmed', reason: 'No answer after 10 s.' });
    silent = false;
    expect((await run.source.retry())[0].outcome).toBe('done');
    expect(run.saved).toHaveLength(1);
    run.source.dispose();
  });
});
