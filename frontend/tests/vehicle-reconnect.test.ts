import { describe, expect, it, vi } from 'vitest';
import type { LiveEvent } from '@/source/live';
import { backend, openVehicle, withFinding, type Snapshot } from './support/vehicle';

/**
 * The connection of one vehicle breaks after event N, more happens meanwhile, and what was sent
 * already comes again.  Everything has to be there once.
 */
const one = withFinding('DOWNLOAD_STALLED');
const stateAt = (most: number): Snapshot => one.stateAt((state) => state.last_event_id <= most);
const FIRST = stateAt(120);
const LATER = one.stateAt((state) => state.session.runner_state === 'RUNNING');
const numbers = (list: readonly { event_id: number }[]) => list.map((item) => item.event_id);

async function following() {
  const server = backend(FIRST, one.events.slice(0, FIRST.last_event_id));
  const source = await openVehicle(server);
  const history = () => source.getState().detail!.history;
  await vi.waitFor(() => expect(history().read).toBe(FIRST.last_event_id));
  return { server, source, history };
}
/** Every event once and in order, every report one point, and the finding with its history. */
function whole(source: Awaited<ReturnType<typeof following>>['source'], events: LiveEvent[]) {
  const { detail, vehicles } = source.getState();
  const { log, points, reports } = detail!.history;
  const sent = events.flatMap((event) => (event.sample === null ? [] : [event.sample]));
  expect(numbers(log)).toEqual(numbers(events));
  expect(points.map((point) => point.source_sequence)).toEqual(
    sent.map((sample) => sample.source_sequence),
  );
  expect(reports).toBe(sent.length);
  expect(vehicles[0].findings.map((finding) => finding.code)).toEqual(['DOWNLOAD_STALLED']);
}

describe('one vehicle after a broken connection', () => {
  it('has every event once: those that came meanwhile, and none of the repeated ones twice', async () => {
    const { server, source, history } = await following();
    server.state = LATER;
    server.events = one.events.slice(0, LATER.last_event_id);
    const links = new Set<string>();
    source.subscribe(() => links.add(source.getState().link));
    server.cut();
    await vi.waitFor(() => expect(history().read).toBe(LATER.last_event_id), { timeout: 5000 });
    // Everything once more, in order and the last ones again.
    const repeated = [...server.events, ...server.events.slice(-30)];
    server.open.forEach((send) => repeated.forEach((event) => send('session_event', event)));
    server.open.forEach((send) => send('state', LATER));
    await new Promise((resolve) => setTimeout(resolve, 60));
    expect([...links][0]).toBe('reconnecting');
    expect(source.getState().link).toBe('live');
    whole(source, server.events);
    // What is known already does not end the connection either.
    expect(server.open.size).toBe(1);
    expect(server.streams).toBe(2);
    source.dispose();
  });

  it('events repeated before their state has come are there once, on the same connection', async () => {
    const { server, source, history } = await following();
    const next = one.events.slice(FIRST.last_event_id, LATER.last_event_id);
    server.events = one.events.slice(0, LATER.last_event_id);
    const send = [...server.open][0];
    for (const event of [...next.slice(0, 5), ...next.slice(0, 5), ...next])
      send('session_event', event);
    send('state', LATER);
    await vi.waitFor(() => expect(history().read).toBe(LATER.last_event_id));
    whole(source, server.events);
    expect(server.streams).toBe(1);
    expect(server.open.size).toBe(1);
    source.dispose();
  });

  it('goes on from its own position and asks for nothing that it has', async () => {
    const { server, source, history } = await following();
    server.log.length = 0;
    server.state = LATER;
    server.events = one.events.slice(0, LATER.last_event_id);
    server.cut();
    await vi.waitFor(() => expect(history().read).toBe(LATER.last_event_id), { timeout: 5000 });
    expect(server.log.filter((line) => line.endsWith('/stream'))).toHaveLength(1);
    expect(server.after.at(-1)).toBe(FIRST.last_event_id);
    source.dispose();
  });

  it('"resync": a new state is read, and it goes on without a loss or a double', async () => {
    const { server, source, history } = await following();
    server.log.length = 0;
    server.state = LATER;
    server.events = one.events.slice(0, LATER.last_event_id);
    server.open.forEach((send) =>
      send('resync', { reason: 'CURSOR_AHEAD', last_event_id: FIRST.last_event_id }),
    );
    await vi.waitFor(() => expect(history().read).toBe(LATER.last_event_id), { timeout: 5000 });
    const verbs = server.log.map((line) => line.split('/').at(-1));
    expect(verbs.indexOf('diagnostics')).toBeLessThan(verbs.indexOf('stream'));
    expect(verbs.indexOf('diagnostics')).toBeGreaterThanOrEqual(0);
    await vi.waitFor(() => expect(source.getState().link).toBe('live'));
    whole(source, server.events);
    source.dispose();
  });

  it('a missing number ends the stream, and the next one closes the hole', async () => {
    const { server, source, history } = await following();
    server.state = LATER;
    server.events = one.events.slice(0, LATER.last_event_id);
    server.open.forEach((send) => send('session_event', server.events[FIRST.last_event_id + 3]));
    await vi.waitFor(() => expect(history().read).toBe(LATER.last_event_id), { timeout: 5000 });
    whole(source, server.events);
    source.dispose();
  });

  it('leaving the page closes its stream', async () => {
    const { server, source } = await following();
    expect(server.open.size).toBe(1);
    source.dispose();
    await vi.waitFor(() => expect(server.open.size).toBe(0));
  });
});
