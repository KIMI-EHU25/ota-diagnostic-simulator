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
import { LIVE_WORDS } from '@/source/words';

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

function emptyState(speed: number): SourceState {
  return {
    status: 'loading',
    error: null,
    positionMs: null,
    vehiclePositionMs: {},
    link: 'none',
    timeOriginSimMs: null,
    paused: true,
    ended: false,
    speed,
    axisMaxMs: 0,
    vehicles: [],
    capabilities: CAPABILITIES,
    provenance: null,
    words: LIVE_WORDS,
    runIds: null,
    lastResults: null,
    lastCommand: null,
  };
}

export function createLiveSource(options: LiveSourceOptions = {}): LiveComparisonSource {
  const base = (options.baseUrl ?? '/api/v1').replace(/\/$/, '');
  const fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
  const chosenSpeed = options.speed ?? 60;
  const listeners = new Set<() => void>();
  let runAbort = new AbortController();
  let disposed = false;
  const diagErrors = new Map<
    string,
    { kind: 'not-found' | 'unreachable' | 'failed'; message: string }
  >();
  const autoWait = new RetryWait();
  let usedSessionIds = false;
  const wakes = new Map<string, () => void>();
  let autoTimer: ReturnType<typeof setTimeout> | null = null;
  let state: SourceState = emptyState(chosenSpeed);
  let clients: LiveClient[] = [];
  let knownIds: string[] = [];
  let attemptKey: string | null = null;
  let pendingStarts: string[] = [];
  let lastFailed: {
    kind: 'play' | 'pause' | 'seekToEnd' | 'setSpeed';
    value?: number;
    failed: Set<string>;
  } | null = null;
  let following = false;
  let followEpoch = 0;
  let creating: Promise<CommandResult> | null = null;
  let autoKind: 'create' | 'read' = 'create';
  let lastCommandResults: CommandResult | null = null;
  let createPending = false;
  let noticeSeq = 0;

  function emit(): void {
    for (const listener of [...listeners]) listener();
  }

  async function readJson(response: Response): Promise<unknown> {
    return response.json() as Promise<unknown>;
  }

  function clearAuto(): void {
    if (autoTimer !== null) clearTimeout(autoTimer);
    autoTimer = null;
  }

  function scheduleAuto(kind: 'create' | 'read' = 'create'): void {
    if (disposed || autoTimer !== null) return;
    autoKind = kind;
    autoTimer = setTimeout(() => {
      autoTimer = null;
      if (disposed) return;
      if (autoKind === 'read') void readKnown();
      else void startComparison();
    }, autoWait.next() * 1000);
  }

  async function diagnostics(client: LiveClient): Promise<boolean> {
    try {
      const response = await fetchImpl(`${base}/sessions/${client.sessionId}/diagnostics`, {
        headers: { Accept: 'application/json' },
        signal: runAbort.signal,
      });
      if (!response.ok) {
        const message = await serverWords(response);
        diagErrors.set(client.sessionId, {
          kind: response.status === 404 ? 'not-found' : 'failed',
          message: `The backend answered ${response.status}: ${message}`,
        });
        return false;
      }
      const body = await readJson(response);
      const ok = client.recover(body);
      if (ok) {
        diagErrors.delete(client.sessionId);
        clearAuto();
        autoWait.progress();
        if (state.error !== null) state = { ...state, error: null };
      }
      return ok;
    } catch {
      diagErrors.set(client.sessionId, {
        kind: 'unreachable',
        message: 'The backend could not be reached. Trying again.',
      });
      return false;
    }
  }

  function sleepFor(id: string, ms: number): Promise<void> {
    return new Promise((resolve) => {
      const done = () => {
        clearTimeout(timer);
        wakes.delete(id);
        resolve();
      };
      const timer = setTimeout(done, ms);
      wakes.set(id, done);
    });
  }

  function wake(id: string): void {
    wakes.get(id)?.();
  }

  function linkOf(): SourceState['link'] {
    const views = clients
      .map((client) => client.view)
      .filter((view): view is NonNullable<typeof view> => view !== null);
    if (views.length === 0) return 'none';
    if (clients.length === 3 && clients.every((client) => client.finished())) return 'ended';
    if (views.some((view) => view.session.runner_state === 'RESTART_PAUSED'))
      return 'restart-paused';
    if (clients.some((client) => !client.finished() && (client.stale || client.view === null)))
      return 'reconnecting';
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
    const shared =
      allThree && times[0] !== null && times.every((value) => value === times[0]) ? times[0] : null;
    const vehicles: VehicleAtPosition[] = reads.map((read) => read.vehicle);
    const vehiclePositionMs: Record<string, number | null> = {};
    const vehicleSessionIds: Record<string, string> = {};
    for (const read of reads) {
      vehiclePositionMs[read.vehicle.vehicle.synthetic_code] = read.positionMs;
      const view = clients.find(
        (item) => item.view?.session.synthetic_code === read.vehicle.vehicle.synthetic_code,
      )?.view;
      if (view !== undefined && view !== null)
        vehicleSessionIds[read.vehicle.vehicle.synthetic_code] = String(view.session.id);
    }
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
      vehicleSessionIds,
      hasUnstarted: views.some((view) => view.session.runner_state === 'CREATED'),
      link: linkOf(),
      timeOriginSimMs: reads.find((read) => read.originSimMs !== null)?.originSimMs ?? null,
      paused: paused || ended,
      ended,
      speed,
      axisMaxMs: Math.max(0, ...times.filter((value): value is number => value !== null)),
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
    const outcomes = await Promise.all(clients.map((client) => diagnostics(client)));
    if (outcomes.some((ok) => ok)) {
      if (outcomes.every((ok) => ok)) state = { ...state, error: null };
    }
    publish();
  }

  function outcome(
    vehicleId: string,
    result: 'done' | 'refused' | 'not-confirmed',
    reason: string | null,
  ): VehicleCommandResult {
    return { vehicleId, outcome: result, reason };
  }

  /** One command for the vehicles in `targets`, with its own result for each. */
  async function allVehicles(
    kind: 'play' | 'pause' | 'seekToEnd' | 'setSpeed',
    request: (client: LiveClient) => Promise<Response>,
    value?: number,
    targets: LiveClient[] = clients,
  ): Promise<CommandResult> {
    const failed = new Set<string>();
    const results = await Promise.all(
      targets.map(async (client): Promise<VehicleCommandResult> => {
        try {
          const response = await request(client);
          if (response.ok) {
            if (kind === 'play')
              pendingStarts = pendingStarts.filter((id) => id !== client.sessionId);
            await diagnostics(client);
            wake(client.sessionId);
            publish();
            return outcome(client.sessionId, 'done', null);
          }
          const reason = await serverWords(response);
          await diagnostics(client);
          publish();
          const unconfirmed = [502, 503, 504].includes(response.status);
          if (unconfirmed) failed.add(client.sessionId);
          return outcome(client.sessionId, unconfirmed ? 'not-confirmed' : 'refused', reason);
        } catch {
          failed.add(client.sessionId);
          return outcome(client.sessionId, 'not-confirmed', 'The server could not be reached.');
        }
      }),
    );
    lastFailed = failed.size > 0 ? { kind, value, failed } : null;
    lastCommandResults = results;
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
            signal: runAbort.signal,
          });
          if (response.ok) {
            pendingStarts = pendingStarts.filter((item) => item !== id);
            await diagnostics(client);
            wake(id);
            return outcome(id, 'done', null);
          }
          const reason = await serverWords(response);
          await diagnostics(client);
          if ([502, 503, 504].includes(response.status))
            return outcome(id, 'not-confirmed', reason);
          pendingStarts = pendingStarts.filter((item) => item !== id);
          return outcome(id, 'refused', reason);
        } catch {
          return outcome(id, 'not-confirmed', 'The server could not be reached.');
        }
      }),
    );
    const startFailed = new Set(
      results.filter((r) => r.outcome === 'not-confirmed').map((r) => r.vehicleId),
    );
    if (startFailed.size > 0) lastFailed = { kind: 'play', value: undefined, failed: startFailed };
    lastCommandResults = results;
    publish();
    return results;
  }

  async function openKnown(ids: readonly string[]): Promise<CommandResult> {
    knownIds = [...ids];
    clients = ids.map((id) => new LiveClient(id));
    pendingStarts = [];
    state = { ...state, runIds: [...ids] };
    emit();
    return readKnown();
  }

  async function readKnown(): Promise<CommandResult> {
    await readAll();
    const missing = clients.find((client) => client.view === null);
    if (missing !== undefined) {
      const info = diagErrors.get(missing.sessionId);
      const error =
        info?.kind === 'not-found'
          ? 'This run does not exist on this backend.'
          : info?.kind === 'failed'
            ? `${info.message} Trying again.`
            : (info?.message ?? 'The backend could not be reached. Trying again.');
      state = { ...state, status: 'error', error, link: 'none' };
      emit();
      if (info?.kind !== 'not-found') scheduleAuto('read');
      return [];
    }
    if (state.error !== null) state = { ...state, error: null };
    publish();
    followAll();
    return clients.map((client) => outcome(client.sessionId, 'done', null));
  }

  async function create(): Promise<CommandResult> {
    attemptKey ??=
      typeof crypto !== 'undefined' && 'randomUUID' in crypto
        ? crypto.randomUUID()
        : `live-${Date.now()}`;
    const replacing = clients.length > 0;
    const previousState = state;
    if (!replacing) {
      state = { ...state, status: 'loading', error: null, link: 'none', vehicles: [] };
      emit();
    }
    const hasOpenTable = previousState.vehicles.length > 0;
    const failCreate = (message: string, httpStatus: number | undefined): CommandResult => {
      const retryable = httpStatus === undefined || httpStatus >= 500;
      if (!hasOpenTable) createPending = true;
      if (replacing) {
        if (hasOpenTable) {
          // beside an open run: change only the message, never the run, and never retry by itself
          const clean = message.replace(' Trying again.', '');
          noticeSeq += 1;
          state = {
            ...state,
            status: 'ready',
            error: null,
            notice: `No new run was created. ${clean}`,
          };
          emit();
        } else {
          const text =
            retryable && !message.includes('Trying again') ? `${message} Trying again.` : message;
          state = { ...state, status: 'error', error: text, notice: null };
          emit();
          if (retryable) scheduleAuto('create');
        }
      } else {
        const text =
          retryable && !message.includes('Trying again') ? `${message} Trying again.` : message;
        state = { ...state, status: 'error', error: text };
        emit();
        if (retryable) scheduleAuto('create');
      }
      return [];
    };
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
        signal: runAbort.signal,
      });
    } catch {
      return failCreate('The backend could not be reached. Trying again.', undefined);
    }
    if (!response.ok) {
      const reason = await serverWords(response);
      return failCreate(`The backend answered ${response.status}: ${reason}`, response.status);
    }
    let body: unknown;
    try {
      body = await readJson(response);
    } catch {
      return failCreate('The comparison answer could not be read.', 400);
    }
    const ids = isObject(body) && Array.isArray(body.session_ids) ? body.session_ids : null;
    if (
      ids === null ||
      ids.length !== 3 ||
      ids.some((id) => typeof id !== 'string') ||
      new Set(ids).size !== 3
    ) {
      return failCreate('The comparison did not name three different sessions.', 400);
    }
    attemptKey = null;
    createPending = false;
    clearAuto();
    if (replacing) {
      runAbort.abort();
      runAbort = new AbortController();
      followEpoch += 1;
      following = false;
      diagErrors.clear();
    }
    state = {
      ...state,
      error: null,
      notice: null,
      runIds: [...(ids as string[])],
      lastResults: null,
      lastCommand: null,
    };
    emit();
    knownIds = ids as string[];
    clients = knownIds.map((id) => new LiveClient(id));
    pendingStarts = [...knownIds];
    const starts = await startPending();
    state = { ...state, lastResults: starts, lastCommand: 'Start' };
    await readAll();
    if (clients.some((client) => client.view !== null)) followAll();
    return starts;
  }

  async function followOne(client: LiveClient): Promise<void> {
    const wait = new RetryWait();
    while (!disposed && clients.includes(client)) {
      if (client.finished()) return;
      const beforeS = client.S;
      const beforeP = client.p;
      let response: Response;
      try {
        response = await fetchImpl(
          `${base}/sessions/${client.sessionId}/stream?numbering=public-1&after=${client.p}`,
          { headers: { Accept: 'text/event-stream' }, signal: runAbort.signal },
        );
      } catch {
        if (disposed || !clients.includes(client)) return;
        client.disconnect();
        publish();
        await diagnostics(client);
        publish();
        if (client.S > beforeS || client.p > beforeP) wait.progress();
        await sleepFor(client.sessionId, wait.next() * 1000);
        continue;
      }
      if (response.status === 204) {
        client.handle204();
        await response.body?.cancel();
        publish();
        await diagnostics(client);
        publish();
        if (client.finished() || disposed) return;
        if (client.S > beforeS || client.p > beforeP) wait.progress();
        await sleepFor(client.sessionId, wait.next() * 1000);
        continue;
      }
      if (!response.ok) {
        await serverWords(response);
        client.disconnect();
        publish();
        await diagnostics(client);
        publish();
        if (disposed) return;
        if (client.S > beforeS || client.p > beforeP) wait.progress();
        await sleepFor(client.sessionId, wait.next() * 1000);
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
          }
        }
      } catch {
        if (disposed) return;
      }
      client.disconnect();
      publish();
      if (disposed || !clients.includes(client)) return;
      if (stop === 'end' && client.finished()) return;
      await diagnostics(client);
      publish();
      if (client.finished() || disposed) return;
      if (client.S > beforeS || client.p > beforeP) wait.progress();
      await sleepFor(client.sessionId, wait.next() * 1000);
      if (stop === 'end') return;
    }
  }

  function followAll(): void {
    if (following || disposed) return;
    following = true;
    const epoch = followEpoch;
    void Promise.all(clients.map((client) => followOne(client))).finally(() => {
      if (epoch === followEpoch) following = false;
    });
  }

  function mergeResults(results: CommandResult): CommandResult {
    const byId = new Map(results.map((result) => [result.vehicleId, result] as const));
    return clients.map(
      (client) => byId.get(client.sessionId) ?? outcome(client.sessionId, 'done', null),
    );
  }

  async function command(
    kind: 'play' | 'pause' | 'seekToEnd' | 'setSpeed',
    speed?: number,
    targets?: LiveClient[],
  ): Promise<CommandResult> {
    if (clients.length === 0) {
      return kind === 'play' ? startComparison() : [];
    }
    lastFailed = null;
    const noticeAtStart = noticeSeq;
    if (clients.some((client) => client.stale || client.view === null)) {
      await readAll();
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
      return allVehicles(
        'setSpeed',
        (client) =>
          fetchImpl(`${base}/sessions/${client.sessionId}/speed`, {
            method: 'PATCH',
            headers: { 'content-type': 'application/json', Accept: 'application/json' },
            body: JSON.stringify({ speed: value }),
            signal: runAbort.signal,
          }),
        value,
        targets,
      ).then((results) => {
        const merged = mergeResults(results);
        if (merged.some((r) => r.outcome === 'done') && noticeSeq === noticeAtStart) {
          state = { ...state, notice: null };
          publish();
        }
        return merged;
      });
    }
    const pre = new Map<string, VehicleCommandResult>();
    const eligible: LiveClient[] = [];
    const anyCreated = clients.some((client) => client.view?.session.runner_state === 'CREATED');
    const playTargets =
      kind === 'play' && anyCreated
        ? clients.filter((client) => client.view?.session.runner_state === 'CREATED')
        : null;
    for (const client of clients) {
      if (kind === 'play' && playTargets !== null && !playTargets.includes(client)) continue;
      if (targets !== undefined && !targets.includes(client)) continue;
      const runner = client.view?.session.runner_state;
      if (runner === undefined) {
        pre.set(client.sessionId, outcome(client.sessionId, 'refused', 'does not run'));
        continue;
      }
      if (kind === 'pause' && runner !== 'RUNNING') {
        pre.set(client.sessionId, outcome(client.sessionId, 'refused', 'does not run'));
        continue;
      }
      if (kind !== 'pause' && TERMINAL.has(runner)) {
        pre.set(client.sessionId, outcome(client.sessionId, 'refused', 'has already ended'));
        continue;
      }
      if (kind === 'play' && runner === 'RUNNING') {
        pre.set(client.sessionId, outcome(client.sessionId, 'refused', 'is already running'));
        continue;
      }
      if (kind === 'seekToEnd' && runner === 'CREATED') {
        pre.set(client.sessionId, outcome(client.sessionId, 'refused', 'does not run'));
        continue;
      }
      if (targets === undefined || targets.includes(client)) eligible.push(client);
    }
    const fetchFor = (client: LiveClient): Promise<Response> => {
      const runner = client.view?.session.runner_state;
      if (runner === undefined) {
        return Promise.resolve(new Response(null, { status: 409 }));
      }
      if (kind === 'pause') {
        return fetchImpl(`${base}/sessions/${client.sessionId}/pause`, {
          method: 'POST',
          signal: runAbort.signal,
        });
      }
      if (runner === 'CREATED' || pendingStarts.includes(client.sessionId)) {
        return fetchImpl(`${base}/sessions/${client.sessionId}/start`, {
          method: 'POST',
          signal: runAbort.signal,
        });
      }
      if (PAUSED.has(runner)) {
        return fetchImpl(`${base}/sessions/${client.sessionId}/resume`, {
          method: 'POST',
          signal: runAbort.signal,
        });
      }
      return Promise.resolve(new Response(null, { status: 200 }));
    };
    return allVehicles(kind, fetchFor, undefined, eligible).then((results) => {
      if (kind === 'play' && anyCreated) {
        if (results.some((r) => r.outcome === 'done') && noticeSeq === noticeAtStart)
          state = { ...state, notice: null };
        return results;
      }
      const byId = new Map([
        ...pre,
        ...results.map((result) => [result.vehicleId, result] as const),
      ]);
      const full = clients.map(
        (client) => byId.get(client.sessionId) ?? outcome(client.sessionId, 'done', null),
      );
      lastCommandResults = full;
      if (full.some((r) => r.outcome === 'done') && noticeSeq === noticeAtStart) {
        state = { ...state, notice: null };
        publish();
      }
      return full;
    });
  }

  async function startVehicle(vehicleId: string): Promise<CommandResult> {
    const target = clients.find((client) => client.sessionId === vehicleId);
    if (target === undefined) return [];
    const result = await allVehicles(
      'play',
      (client) =>
        fetchImpl(`${base}/sessions/${client.sessionId}/start`, {
          method: 'POST',
          signal: runAbort.signal,
        }),
      undefined,
      [target],
    );
    state = { ...state, lastResults: result, lastCommand: 'Start' };
    publish();
    return result;
  }

  function startComparison(): Promise<CommandResult> {
    if (creating !== null) return creating;
    const openAddress = options.sessionIds !== undefined && !usedSessionIds;
    if (openAddress) usedSessionIds = true;
    creating = (openAddress ? openKnown(options.sessionIds ?? []) : create()).finally(() => {
      creating = null;
    });
    return creating;
  }

  function retry(): Promise<CommandResult> {
    if (disposed) return Promise.resolve([]);
    if (lastFailed !== null) {
      const failed = lastFailed;
      lastFailed = null;
      const targets = clients.filter((client) => failed.failed.has(client.sessionId));
      const previous = lastCommandResults ?? [];
      return command(failed.kind, failed.value, targets).then((repeated) => {
        const byId = new Map(repeated.map((r) => [r.vehicleId, r] as const));
        const merged = previous.map((r) =>
          failed.failed.has(r.vehicleId) ? (byId.get(r.vehicleId) ?? r) : r,
        );
        lastCommandResults = merged;
        return merged;
      });
    }
    if (createPending || clients.length === 0) return startComparison();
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
    return readKnown();
  }

  return {
    subscribe(listener: () => void): () => void {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    getState: () => state,
    play: () => command('play'),
    pause: () => command('pause'),
    seek: () => {
      lastFailed = null;
      return Promise.resolve(
        clients.map((client) =>
          outcome(client.sessionId, 'refused', 'A live run cannot be seeked.'),
        ),
      );
    },
    seekToEnd: () => command('seekToEnd'),
    setSpeed: (multiplier: number) => command('setSpeed', multiplier),
    restart: () => {
      lastFailed = null;
      return Promise.resolve(
        clients.map((client) =>
          outcome(client.sessionId, 'refused', 'A live run cannot be restarted.'),
        ),
      );
    },
    retry,
    startVehicle,
    dismissNotice: () => {
      if (state.notice) {
        state = { ...state, notice: null };
        emit();
      }
    },
    dispose(): void {
      disposed = true;
      clearAuto();
      runAbort.abort();
      for (const wakeOne of [...wakes.values()]) wakeOne();
      listeners.clear();
    },
    startComparison,
  };
}
