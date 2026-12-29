/**
 * The live implementation of ComparisonSource.
 *
 * The source creates or opens one 50% bundle, follows the three streams with LiveClient
 * and publishes the server's own snapshot values.  It never computes a finding,
 * assessment or check; it only checks the fields the cards need and names a missing one.
 */

import type { VehicleAtPosition } from '@/contracts';
import type {
  CommandResult,
  ComparisonSource,
  SourceCapabilities,
  SourceState,
  VehicleCommandResult,
} from '@/source/types';
import { LiveClient } from './client';
import { RetryWait } from './backoff';
import { MissingField, readLiveVehicle, type LiveVehicleRead } from './read';
import { readSse } from './sse';

export interface LiveSourceOptions {
  baseUrl?: string;
  fetchImpl?: typeof fetch;
  sessionIds?: readonly string[];
  speed?: number;
}

export interface LiveComparisonSource extends ComparisonSource {
  /** Every command of the live source has one result per vehicle. */
  play(): Promise<CommandResult>;
  pause(): Promise<CommandResult>;
  seek(positionMs: number): Promise<CommandResult>;
  seekToEnd(): Promise<CommandResult>;
  setSpeed(multiplier: number): Promise<CommandResult>;
  restart(): Promise<CommandResult>;
  retry(): Promise<CommandResult>;
  /** Create a new 50% bundle with a fresh key and start its three sessions. */
  startComparison(): Promise<CommandResult>;
}

const LIVE_SPEEDS = [10, 30, 60, 120] as const;
const TERMINAL = new Set(['FINISHED', 'CANCELLED']);
const PAUSED = new Set(['OPERATOR_PAUSED', 'RESTART_PAUSED']);
const CAPABILITIES: SourceCapabilities = {
  seek: false,
  speeds: LIVE_SPEEDS,
  restart: false,
  checkpoints: [],
};

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

async function serverWords(response: Response): Promise<string> {
  try {
    const body: unknown = await response.json();
    if (isObject(body) && typeof body.message === 'string' && body.message.length > 0)
      return body.message;
    if (isObject(body) && typeof body.code === 'string')
      return `The server refused the request (${body.code}).`;
  } catch {
    /* no JSON body */
  }
  return `The server answered ${response.status}.`;
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function emptyState(speed: number): SourceState {
  return {
    status: 'loading',
    error: null,
    positionMs: null,
    vehiclePositionMs: {},
    link: 'none',
    timeOriginSimMs: 0,
    paused: true,
    ended: false,
    speed,
    axisMaxMs: 0,
    vehicles: [],
    capabilities: CAPABILITIES,
    provenance: null,
  };
}

export function createLiveSource(options: LiveSourceOptions = {}): LiveComparisonSource {
  const base = (options.baseUrl ?? '/api/v1').replace(/\/$/, '');
  const fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
  const chosenSpeed = options.speed ?? 60;
  const listeners = new Set<() => void>();
  const controller = new AbortController();
  let disposed = false;
  let state: SourceState = emptyState(chosenSpeed);
  let clients: LiveClient[] = [];
  let knownIds: string[] = [];
  let attemptKey: string | null = null;
  let pendingStarts: string[] = [];
  let lastFailed: { kind: 'play' | 'pause' | 'seekToEnd' | 'setSpeed'; value?: number } | null =
    null;
  let following = false;
  let creating: Promise<CommandResult> | null = null;

  function emit(): void {
    for (const listener of [...listeners]) listener();
  }

  async function readJson(response: Response): Promise<unknown> {
    return response.json() as Promise<unknown>;
  }

  async function diagnostics(client: LiveClient): Promise<boolean> {
    try {
      const response = await fetchImpl(`${base}/sessions/${client.sessionId}/diagnostics`, {
        headers: { Accept: 'application/json' },
        signal: controller.signal,
      });
      if (!response.ok) return false;
      const body = await readJson(response);
      return client.applyState(body);
    } catch {
      return false;
    }
  }

  function linkOf(): SourceState['link'] {
    const views = clients
      .map((client) => client.view)
      .filter((view): view is NonNullable<typeof view> => view !== null);
    if (views.length === 0) return 'none';
    if (views.some((view) => view.session.runner_state === 'RESTART_PAUSED'))
      return 'restart-paused';
    if (clients.some((client) => client.stale || client.view === null)) return 'reconnecting';
    return 'live';
  }

  function publish(): void {
    if (disposed) return;
    const reads: LiveVehicleRead[] = [];
    try {
      for (const client of clients) {
        if (client.view !== null) reads.push(readLiveVehicle(client.view, client));
      }
    } catch (error) {
      const message =
        error instanceof MissingField ? error.message : 'The live snapshot could not be read.';
      state = { ...state, status: 'error', error: message, link: linkOf() };
      emit();
      return;
    }
    const allThree = reads.length === clients.length && clients.length === 3;
    const times = reads.map((read) => read.positionMs);
    const shared = allThree && times.every((value) => value === times[0]) ? times[0] : null;
    const vehicles: VehicleAtPosition[] = reads.map((read) => read.vehicle);
    const vehiclePositionMs: Record<string, number> = {};
    for (const read of reads)
      vehiclePositionMs[read.vehicle.vehicle.synthetic_code] = read.positionMs;
    const views = clients
      .map((client) => client.view)
      .filter((view): view is NonNullable<typeof view> => view !== null);
    const ended =
      views.length === 3 && views.every((view) => TERMINAL.has(view.session.runner_state));
    const paused =
      views.length === 3 && views.every((view) => view.session.runner_state !== 'RUNNING');
    const first = views[0];
    const policy = first !== undefined && isObject(first.policy) ? first.policy : {};
    const speedRaw = first?.session.requested_speed;
    const speed = typeof speedRaw === 'number' ? speedRaw : state.speed;
    state = {
      ...state,
      status: state.error === null ? 'ready' : 'error',
      positionMs: shared,
      vehiclePositionMs,
      link: linkOf(),
      timeOriginSimMs: reads[0]?.originSimMs ?? 0,
      paused: paused || ended,
      ended,
      speed,
      axisMaxMs: times.length > 0 ? Math.max(...times) : 0,
      vehicles,
      provenance:
        first === undefined
          ? null
          : {
              policyVersion: String(policy.version ?? ''),
              policyHash: String(policy.hash ?? ''),
              engineVersion: String(first.session.engine_version ?? ''),
            },
    };
    emit();
  }

  async function readAll(): Promise<void> {
    await Promise.all(clients.map((client) => diagnostics(client)));
    publish();
  }

  function outcome(
    vehicleId: string,
    result: 'done' | 'refused' | 'not-confirmed',
    reason: string | null,
  ): VehicleCommandResult {
    return { vehicleId, outcome: result, reason };
  }

  /** One command for every vehicle, with its own result, independent of the others. */
  async function allVehicles(
    kind: 'play' | 'pause' | 'seekToEnd' | 'setSpeed',
    request: (client: LiveClient) => Promise<Response>,
  ): Promise<CommandResult> {
    const results = await Promise.all(
      clients.map(async (client): Promise<VehicleCommandResult> => {
        try {
          const response = await request(client);
          if (response.ok) return outcome(client.sessionId, 'done', null);
          const reason = await serverWords(response);
          await diagnostics(client);
          publish();
          if (response.status === 503) {
            lastFailed = { kind };
            return outcome(client.sessionId, 'not-confirmed', reason);
          }
          return outcome(client.sessionId, 'refused', reason);
        } catch {
          lastFailed = { kind };
          return outcome(client.sessionId, 'not-confirmed', 'The server could not be reached.');
        }
      }),
    );
    publish();
    return results;
  }

  async function startPending(): Promise<CommandResult> {
    const ids = [...pendingStarts];
    const results = await Promise.all(
      ids.map(async (id): Promise<VehicleCommandResult> => {
        const client = clients.find((item) => item.sessionId === id);
        if (client === undefined) return outcome(id, 'refused', 'The session is not in this run.');
        try {
          const response = await fetchImpl(`${base}/sessions/${id}/start`, {
            method: 'POST',
            headers: { Accept: 'application/json' },
            signal: controller.signal,
          });
          if (response.ok) {
            pendingStarts = pendingStarts.filter((item) => item !== id);
            return outcome(id, 'done', null);
          }
          const reason = await serverWords(response);
          await diagnostics(client);
          if (response.status === 503) return outcome(id, 'not-confirmed', reason);
          pendingStarts = pendingStarts.filter((item) => item !== id);
          return outcome(id, 'refused', reason);
        } catch {
          return outcome(id, 'not-confirmed', 'The server could not be reached.');
        }
      }),
    );
    publish();
    return results;
  }

  async function openKnown(ids: readonly string[]): Promise<CommandResult> {
    knownIds = [...ids];
    clients = ids.map((id) => new LiveClient(id));
    pendingStarts = [];
    await readAll();
    if (clients.some((client) => client.view === null)) {
      const missing = clients.find((client) => client.view === null);
      state = {
        ...state,
        status: 'error',
        error: `The live session ${missing?.sessionId ?? ''} could not be read.`,
        link: 'none',
      };
      emit();
      return [];
    }
    const results = await Promise.all(
      clients.map(async (client): Promise<VehicleCommandResult> => {
        if (client.view === null || TERMINAL.has(client.view.session.runner_state))
          return outcome(client.sessionId, 'done', null);
        if (client.view.session.runner_state !== 'CREATED')
          return outcome(client.sessionId, 'done', null);
        try {
          const response = await fetchImpl(`${base}/sessions/${client.sessionId}/start`, {
            method: 'POST',
            headers: { Accept: 'application/json' },
            signal: controller.signal,
          });
          if (response.ok) return outcome(client.sessionId, 'done', null);
          const reason = await serverWords(response);
          await diagnostics(client);
          return outcome(
            client.sessionId,
            response.status === 503 ? 'not-confirmed' : 'refused',
            reason,
          );
        } catch {
          return outcome(client.sessionId, 'not-confirmed', 'The server could not be reached.');
        }
      }),
    );
    publish();
    if (pendingStarts.length === 0) followAll();
    return results;
  }

  async function create(): Promise<CommandResult> {
    attemptKey ??=
      typeof crypto !== 'undefined' && 'randomUUID' in crypto
        ? crypto.randomUUID()
        : `live-${Date.now()}`;
    state = { ...state, status: 'loading', error: null, link: 'none', vehicles: [] };
    emit();
    let response: Response;
    try {
      response = await fetchImpl(`${base}/comparisons/50`, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          Accept: 'application/json',
          'Idempotency-Key': attemptKey,
        },
        body: JSON.stringify({ speed: chosenSpeed }),
        signal: controller.signal,
      });
    } catch {
      state = {
        ...state,
        status: 'error',
        error: 'The comparison could not be created. The server could not be reached.',
      };
      emit();
      return [];
    }
    if (!response.ok) {
      const reason = await serverWords(response);
      state = { ...state, status: 'error', error: reason };
      emit();
      return [];
    }
    let body: unknown;
    try {
      body = await readJson(response);
    } catch {
      state = { ...state, status: 'error', error: 'The comparison answer could not be read.' };
      emit();
      return [];
    }
    const ids = isObject(body) && Array.isArray(body.session_ids) ? body.session_ids : null;
    if (
      ids === null ||
      ids.length !== 3 ||
      ids.some((id) => typeof id !== 'string') ||
      new Set(ids).size !== 3
    ) {
      state = {
        ...state,
        status: 'error',
        error: 'The comparison did not name three different sessions.',
      };
      emit();
      return [];
    }
    attemptKey = null;
    knownIds = ids as string[];
    clients = knownIds.map((id) => new LiveClient(id));
    pendingStarts = [...knownIds];
    const starts = await startPending();
    await readAll();
    if (clients.some((client) => client.view !== null)) followAll();
    return starts;
  }

  async function followOne(client: LiveClient): Promise<void> {
    const wait = new RetryWait();
    let first = true;
    while (!disposed && clients.includes(client)) {
      let response: Response;
      try {
        response = await fetchImpl(
          `${base}/sessions/${client.sessionId}/stream?after=${client.p}`,
          {
            headers: { Accept: 'text/event-stream' },
            signal: controller.signal,
          },
        );
      } catch {
        if (disposed) return;
        client.disconnect();
        publish();
        await diagnostics(client);
        publish();
        await delay(wait.next() * 1000);
        continue;
      }
      if (response.status === 204) {
        client.handle204();
        await response.body?.cancel();
        publish();
        await diagnostics(client);
        publish();
        if (client.finished() || disposed) return;
        await delay(wait.next() * 1000);
        continue;
      }
      if (!response.ok) {
        await serverWords(response);
        client.disconnect();
        publish();
        await diagnostics(client);
        publish();
        if (disposed) return;
        await delay(wait.next() * 1000);
        continue;
      }
      let stop: string | null = null;
      try {
        const body = response.body;
        if (body !== null) {
          for await (const message of readSse(body)) {
            if (disposed) return;
            const word = client.handleMessage(message.event, message.data);
            if (word === 'snapshot') {
              const ok = await diagnostics(client);
              if (!ok) client.drop();
              else {
                const after = client.afterSnapshot();
                if (after === 'unavailable') client.drop();
              }
            }
            publish();
            if (word !== null && word !== 'snapshot') {
              stop = word;
              break;
            }
            if (first) {
              first = false;
              wait.progress();
            }
          }
        }
      } catch {
        if (disposed) return;
      }
      client.disconnect();
      publish();
      if (disposed) return;
      if (stop === 'end' && client.finished()) return;
      await diagnostics(client);
      publish();
      if (client.finished() || disposed) return;
      wait.progress();
      await delay(wait.next() * 1000);
      if (stop === 'end') return;
    }
  }

  function followAll(): void {
    if (following || disposed) return;
    following = true;
    void Promise.all(clients.map((client) => followOne(client))).finally(() => {
      following = false;
    });
  }

  function command(
    kind: 'play' | 'pause' | 'seekToEnd' | 'setSpeed',
    speed?: number,
  ): Promise<CommandResult> {
    if (clients.length === 0) {
      return kind === 'play' ? startComparison() : Promise.resolve([]);
    }
    if (kind === 'setSpeed') {
      const value = speed ?? state.speed;
      if (!(LIVE_SPEEDS as readonly number[]).includes(value)) {
        return Promise.resolve(
          clients.map((client) =>
            outcome(
              client.sessionId,
              'refused',
              `Speed ${value} is not one of ${LIVE_SPEEDS.join(', ')}.`,
            ),
          ),
        );
      }
      return allVehicles('setSpeed', (client) =>
        fetchImpl(`${base}/sessions/${client.sessionId}/speed`, {
          method: 'PATCH',
          headers: { 'content-type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify({ speed: value }),
          signal: controller.signal,
        }),
      );
    }
    const fetchFor = (client: LiveClient): Promise<Response> => {
      const runner = client.view?.session.runner_state;
      if (runner === undefined) return Promise.resolve(new Response(null, { status: 409 }));
      if (kind === 'pause') {
        if (runner !== 'RUNNING') return Promise.resolve(new Response(null, { status: 200 }));
        return fetchImpl(`${base}/sessions/${client.sessionId}/pause`, {
          method: 'POST',
          signal: controller.signal,
        });
      }
      if (runner === 'CREATED') {
        return fetchImpl(`${base}/sessions/${client.sessionId}/start`, {
          method: 'POST',
          signal: controller.signal,
        });
      }
      if (PAUSED.has(runner)) {
        return fetchImpl(`${base}/sessions/${client.sessionId}/resume`, {
          method: 'POST',
          signal: controller.signal,
        });
      }
      return Promise.resolve(new Response(null, { status: 200 }));
    };
    return allVehicles(kind, fetchFor);
  }

  function startComparison(): Promise<CommandResult> {
    if (creating !== null) return creating;
    creating = (
      options.sessionIds !== undefined && clients.length === 0
        ? openKnown(options.sessionIds)
        : create()
    ).finally(() => {
      creating = null;
    });
    return creating;
  }

  function retry(): Promise<CommandResult> {
    if (disposed) return Promise.resolve([]);
    if (clients.length === 0) return startComparison();
    if (pendingStarts.length > 0) {
      return (async () => {
        await readAll();
        const results = await startPending();
        await readAll();
        if (pendingStarts.length === 0) followAll();
        const byId = new Map(results.map((result) => [result.vehicleId, result]));
        return clients.map(
          (client) => byId.get(client.sessionId) ?? outcome(client.sessionId, 'done', null),
        );
      })();
    }
    if (lastFailed !== null) {
      const failed = lastFailed;
      lastFailed = null;
      return command(failed.kind, failed.value);
    }
    return (async () => {
      await readAll();
      if (clients.every((client) => client.view !== null)) followAll();
      return clients.map((client) => outcome(client.sessionId, 'done', null));
    })();
  }

  return {
    subscribe(listener: () => void): () => void {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    getState: () => state,
    play: () => command('play'),
    pause: () => command('pause'),
    seek: () =>
      Promise.resolve(
        clients.map((client) =>
          outcome(client.sessionId, 'refused', 'A live run cannot be seeked.'),
        ),
      ),
    seekToEnd: () => command('seekToEnd'),
    setSpeed: (multiplier: number) => command('setSpeed', multiplier),
    restart: () =>
      Promise.resolve(
        clients.map((client) =>
          outcome(client.sessionId, 'refused', 'A live run cannot be restarted.'),
        ),
      ),
    retry,
    dispose(): void {
      disposed = true;
      controller.abort();
      listeners.clear();
    },
    startComparison,
  };
}
