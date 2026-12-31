import rawStreams from '../fixtures/live/live-streams.json';
import { createLiveSource, type LiveEvent, type LiveSnapshot } from '@/source/live';

interface Scenario {
  name: string;
  session_id: string;
  messages: { event: string | null; data: unknown }[];
}
const scenarios = (rawStreams as unknown as { scenarios: Scenario[] }).scenarios;

export type Snapshot = LiveSnapshot & {
  session: LiveSnapshot['session'] & { requested_speed: number | 'instant'; pause_reason: unknown };
  readings: Record<string, { state: string; value: unknown; at_sim_ms: unknown; last: unknown }>;
  policy: { version: string; hash: string; parameters: Record<string, string | number> };
  findings: { code: string; status: string; sample_refs: number[] }[];
};
export interface Recorded {
  id: string;
  events: LiveEvent[];
  /** The recorded state with this many events; the last one of them. */
  stateAt: (test: (state: Snapshot) => boolean) => Snapshot;
  last: Snapshot;
}

/** One vehicle as a real backend told it: `bundle 0` to `bundle 2`, or another scenario. */
export function recorded(name: string): Recorded {
  const scenario = scenarios.find((one) => one.name === name)!;
  const of = <T>(kind: string) =>
    scenario.messages.filter((m) => m.event === kind).map((m) => structuredClone(m.data) as T);
  const states = of<Snapshot>('state');
  return {
    id: scenario.session_id,
    events: of<LiveEvent>('session_event'),
    stateAt: (test) => structuredClone(states.filter(test).at(-1)!),
    last: states.at(-1)!,
  };
}

/** The states in which the recorded vehicle sent its reports, was silent, and so on. */
export const vehicles = () => [0, 1, 2].map((n) => recorded(`bundle ${n}`));
export const withFinding = (code: string): Recorded =>
  vehicles().find((one) => one.last.findings.some((finding) => finding.code === code))!;

const BASE = 'http://live.test/api/v1';

/** A backend with one session.  It answers reads only and notes every request. */
export function backend(first: Snapshot, all: readonly LiveEvent[] = []) {
  const server = {
    state: first,
    events: [...all],
    log: [] as string[],
    /** Streams that are open now, and the way to send one more message on them. */
    open: new Set<(event: string, data: unknown) => void>(),
    streams: 0,
    /** The positions from which streams were asked for. */
    after: [] as number[],
    /** Cuts every stream. */
    cut: () => undefined as void,
    missing: false,
  };
  const cuts = new Set<() => void>();
  server.cut = () => [...cuts].forEach((cut) => cut());
  const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { 'content-type': 'application/json' },
    });
  const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    server.log.push(`${init?.method ?? 'GET'} ${url.pathname.replace(/^\/api\/v1/, '')}`);
    if (server.missing) return json({ code: 'NOT_FOUND', message: 'No such session.' }, 404);
    const after = Number(url.searchParams.get('after_event_id') ?? url.searchParams.get('after'));
    if (url.pathname.endsWith('/diagnostics')) return json(server.state);
    if (url.pathname.endsWith('/events')) {
      const items = server.events.filter((one) => one.event_id > after).slice(0, 200);
      return json({ items, next_cursor: null, up_to_event_id: server.events.length });
    }
    if (!url.pathname.endsWith('/stream')) throw new Error(`not a read: ${url.pathname}`);
    const over = ['FINISHED', 'CANCELLED'].includes(server.state.session.runner_state);
    if (over && after === server.events.length) return new Response(null, { status: 204 });
    server.streams += 1;
    server.after.push(after);
    const encoder = new TextEncoder();
    let end = () => undefined as void;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        const send = (event: string, data: unknown) =>
          controller.enqueue(encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`));
        const close = () => {
          server.open.delete(send);
          cuts.delete(close);
          try {
            controller.close();
          } catch {
            /* closed already */
          }
        };
        end = close;
        init?.signal?.addEventListener('abort', close, { once: true });
        cuts.add(close);
        server.open.add(send);
        for (const one of server.events.slice(after)) send('session_event', one);
        send('state', server.state);
        if (over) {
          send('end', {
            runner_state: server.state.session.runner_state,
            last_event_id: server.events.length,
          });
          close();
        }
      },
      cancel: () => end(),
    });
    return new Response(body, { headers: { 'content-type': 'text/event-stream' } });
  }) as typeof fetch;
  return Object.assign(server, { fetchImpl });
}

const browserWindow = {
  locks: null,
  visible: () => true,
  watch: () => () => undefined,
  save: () => undefined,
};

/** The source of the page of one vehicle on such a backend. */
export async function openVehicle(server: ReturnType<typeof backend>) {
  const sessionId = String(server.state.session.id);
  const { fetchImpl } = server;
  const source = createLiveSource({ baseUrl: BASE, fetchImpl, sessionId, browserWindow });
  await source.startComparison();
  return source;
}

/** The recorded state, with the events up to it. */
export function upTo(one: Recorded, state: Snapshot) {
  return backend(state, one.events.slice(0, state.last_event_id));
}
