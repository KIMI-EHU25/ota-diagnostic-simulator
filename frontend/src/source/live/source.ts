/**
 * The live implementation of ComparisonSource.
 *
 * The source creates or opens one 50% bundle, follows the three streams with LiveClient
 * and publishes the server's own snapshot values.  It never computes a finding,
 * assessment or check; it only checks the fields the cards need and names a missing one.
 *
 * With `sessionId` it is the source of the page of one vehicle: the same client, stream and
 * window rule, with the whole history of the run beside the state.
 */

import type { VehicleAtPosition, VehicleDetail } from '@/contracts';
import type {
  CommandOutcome,
  CommandResult,
  ComparisonSource,
  ReportFormat,
  SourceCapabilities,
  SharedStop,
  SourceState,
  VehicleCommandResult,
} from '@/source/types';
import { ANSWER_MS, NoAnswer, StrangeAnswer, ask as askWith, ticks } from './ask';
import { LIMITS, LiveClient } from './client';
import { RetryWait } from './backoff';
import { MissingField, readDetail, readLiveVehicle, reportOf, type LiveVehicleRead } from './read';
import { readSse } from './sse';
import { parseEvent } from './validate';
import { StreamTurn, thisWindow, type BrowserWindow } from './windows';
import { LIVE_WORDS } from '@/source/words';

export interface LiveSourceOptions {
  baseUrl?: string;
  fetchImpl?: typeof fetch;
  sessionIds?: readonly string[];
  /** Opens one vehicle in detail, with its whole history, and never sends a command by itself. */
  sessionId?: string;
  speed?: number;
  /** The window the source is in; the windows of one browser share its connections. */
  browserWindow?: BrowserWindow;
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
  /** Take the streams from the window that has them. */
  continueHere(): void;
}

const LIVE_SPEEDS = [10, 30, 60, 120] as const;
const TERMINAL = new Set(['FINISHED', 'CANCELLED']);
const PAUSED = new Set(['OPERATOR_PAUSED', 'RESTART_PAUSED']);
const NOT_CREATED = 'No new run was created.';
const REPORT_TYPES = { html: 'text/html', json: 'application/json' } as const;
const PERHAPS_CREATED =
  'It is not known whether a new run was created. Press Compare 50% Conditions again: the same request is used.';
const NO_ANSWER = `No answer after ${ANSWER_MS / 1000} s.`;
const AT_STOP = 'it stands at the shared stop until all are there.';
const NOT_REACHED = 'The server could not be reached.';
const STRANGE = 'The answer did not come from the simulator. Is there a sign-in page in between?';
const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
/** After a command the state is read; this long at least, also when the command took all the time. */
const READ_AFTER_MS = 1_000;
/** While the history is read the page shows how far it is, no more often than this. */
const READING_MS = 100;
/** Between two questions for the reports of findings. */
const EVIDENCE_MS = 500;
const CAPABILITIES: SourceCapabilities = {
  seek: false,
  speeds: LIVE_SPEEDS,
  restart: false,
  checkpoints: [],
};

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** The virtual time of a vehicle as it was read last; -1 before its start. */
function timeOf(client: LiveClient): number {
  const session = client.view?.session;
  return session === undefined || session.runner_state === 'CREATED' ? -1 : session.sim_ms;
}

/** A virtual time that a report names; both its forms use the same words for it. */
function timeIn(report: string, field: string): number | null {
  const found = report.match(new RegExp(`${field}[ _]sim_ms(?:":|</td><td>)(\\d+)`));
  return found === null ? null : Number(found[1]);
}

/** The vehicle and the moment that the report itself names; no moment is guessed. */
function reportName(code: string, report: string, format: ReportFormat): string {
  const at = timeIn(report, 'cutoff');
  const began = timeIn(report, 'download[ _]started');
  const moment = at === null || began === null ? '' : `-t${Math.floor((at - began) / 1000)}s`;
  return `ota-report-${code}${moment}.${format}`;
}

/** Why nobody knows whether a command was carried out. */
function whyNot(error: unknown): string {
  if (error instanceof NoAnswer) return NO_ANSWER;
  return error instanceof StrangeAnswer ? STRANGE : NOT_REACHED;
}

/** One press of a control: what it wants, and how those who wait for its result hear of it. */
interface Press {
  what: string;
  go: () => Promise<CommandResult>;
  done: Promise<CommandResult>;
  tell: (result: Promise<CommandResult>) => void;
}

/** The numbers of reports in a finding and in each entry of its history. */
interface FindingRefs {
  sample_refs: number[];
  evidence_history: { sample_refs: number[] }[];
}

/** What came back for one command. */
interface Reply {
  ok: boolean;
  status: number;
  reason: string | null;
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
  const oneVehicle = options.sessionId !== undefined;
  const sessionIds = options.sessionId === undefined ? options.sessionIds : [options.sessionId];
  const expected = oneVehicle ? 1 : 3;
  let runAbort = new AbortController();
  let disposed = false;
  const diagErrors = new Map<
    string,
    { kind: 'not-found' | 'unreachable' | 'no-answer' | 'failed'; message: string }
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
    /** Nothing was sent, so "Repeat" is the same command once more. */
    unsent?: boolean;
    /** The virtual time of each vehicle when the command was sent; before the start -1. */
    sentAt?: ReadonlyMap<string, number>;
  } | null = null;
  /** The report that "Repeat" asks for once more. */
  let unsavedReport: { vehicleId: string; format: ReportFormat } | null = null;
  const browserWindow = options.browserWindow ?? thisWindow();
  const turn = new StreamTurn(browserWindow.locks);
  /** Where the streams of the present run are; 'none' while it needs none. */
  let place: 'none' | 'here' | 'elsewhere' | 'hidden' = 'none';
  let followEpoch = 0;
  /** Vehicles without a stream: what is read of them is true for that moment only. */
  const behind = new Set<LiveClient>();
  /** When the last message about each vehicle came, in `ticks` and by the clock. */
  const heardAt = new Map<LiveClient, { at: number; clock: number }>();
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

  /** One request of the present run, or of `init.signal`, with the limit on waiting. */
  function ask<T>(
    path: string,
    init: RequestInit,
    read: (response: Response) => Promise<T> | T,
    until?: number,
  ): Promise<T> {
    const signal = init.signal ?? runAbort.signal;
    return askWith(fetchImpl, `${base}${path}`, { ...init, signal }, read, until);
  }

  /** One command for one vehicle.  The server answers with that vehicle and its state. */
  function send(id: string, verb: string, init: RequestInit, until: number): Promise<Reply> {
    return ask(
      `/sessions/${id}/${verb}`,
      init,
      async (response) => {
        const { ok, status } = response;
        if (!ok) return { ok, status, reason: await serverWords(response) };
        const text = await response.text();
        let body: unknown = null;
        try {
          body = JSON.parse(text);
        } catch {
          /* no JSON, so not from the server */
        }
        if (!isObject(body) || body.id !== id || typeof body.runner_state !== 'string')
          throw new StrangeAnswer();
        return { ok, status, reason: null };
      },
      until,
    );
  }

  async function diagnostics(
    client: LiveClient,
    until?: number,
    signal: AbortSignal = runAbort.signal,
  ): Promise<boolean> {
    try {
      return await ask(
        `/sessions/${client.sessionId}/diagnostics`,
        { headers: { Accept: 'application/json' }, signal },
        async (response) => {
          if (!response.ok) {
            const message = await serverWords(response);
            diagErrors.set(client.sessionId, {
              kind: response.status === 404 ? 'not-found' : 'failed',
              message: `The backend answered ${response.status}: ${message}`,
            });
            return false;
          }
          const ok = client.recover(await readJson(response));
          if (ok) {
            if (behind.has(client)) client.disconnect();
            heardAt.set(client, { at: ticks(), clock: Date.now() });
            diagErrors.delete(client.sessionId);
            clearAuto();
            autoWait.progress();
            if (state.error !== null) state = { ...state, error: null };
          }
          return ok;
        },
        until,
      );
    } catch (error) {
      if (signal.aborted) return false;
      diagErrors.set(client.sessionId, {
        kind: error instanceof NoAnswer ? 'no-answer' : 'unreachable',
        message: 'The backend could not be reached. Trying again.',
      });
      return false;
    }
  }

  function sleepFor(id: string, ms: number, signal: AbortSignal): Promise<void> {
    return new Promise((resolve) => {
      const done = () => {
        clearTimeout(timer);
        signal.removeEventListener('abort', done);
        wakes.delete(id);
        resolve();
      };
      const timer = setTimeout(done, ms);
      signal.addEventListener('abort', done);
      wakes.set(id, done);
      if (signal.aborted) done();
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
    if (clients.length === expected && clients.every((client) => client.finished())) return 'ended';
    if (place === 'elsewhere') return 'elsewhere';
    if (clients.some((client) => behind.has(client) && !client.finished())) return 'reconnecting';
    if (views.some((view) => view.session.runner_state === 'RESTART_PAUSED'))
      return 'restart-paused';
    if (clients.some((client) => !client.finished() && (client.stale || client.view === null)))
      return 'reconnecting';
    return 'live';
  }

  /** One vehicle that is heard of must not make the old values of another look new. */
  function lastMessageAt(): number | null {
    const old = clients.filter((client) => client.stale && !client.finished());
    const times = (of: readonly LiveClient[]) =>
      of
        .map((client) => heardAt.get(client))
        .filter((heard) => heard !== undefined)
        .sort((a, b) => a.at - b.at);
    const heard = times(old)[0] ?? times(clients).at(-1);
    if (heard === undefined) return null;
    // If the clock was set since then, the time as it is now: never one that has not been yet.
    const set = Math.round(Date.now() - ticks() - (heard.clock - heard.at));
    return Math.abs(set) < 1_000 ? heard.clock : heard.clock + set;
  }

  function publish(): void {
    if (disposed) return;
    const reads: LiveVehicleRead[] = [];
    let detail: VehicleDetail | null = null;
    let missing: number[] = [];
    try {
      for (const client of clients) {
        if (client.view !== null) reads.push(readLiveVehicle(client.view, client));
      }
      if (oneVehicle && clients[0]?.view) {
        // First what the findings refer to now, then the picture, so that both are of one time.
        missing = referredReports(clients[0]);
        detail = readDetail(clients[0].view, clients[0]);
      }
    } catch (error) {
      const message =
        error instanceof MissingField ? error.message : 'The live snapshot could not be read.';
      state = { ...state, status: 'error', error: message, link: linkOf() };
      emit();
      return;
    }
    const complete = reads.length === clients.length && clients.length === expected;
    const times = reads.map((read) => read.positionMs);
    const shared =
      complete && times[0] !== null && times.every((value) => value === times[0]) ? times[0] : null;
    const vehicles: VehicleAtPosition[] = reads.map((read) => read.vehicle);
    const vehiclePositionMs: Record<string, number | null> = {};
    const vehicleSessionIds: Record<string, string> = {};
    const remainingMs: Record<string, number | null> = {};
    for (const read of reads) {
      remainingMs[read.vehicle.vehicle.synthetic_code] = read.remainingMs;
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
      views.length === expected && views.every((view) => TERMINAL.has(view.session.runner_state));
    const paused =
      views.length === expected && views.every((view) => view.session.runner_state !== 'RUNNING');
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
      remainingMs,
      lastMessageAt: lastMessageAt(),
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
      detail,
      sharedStop: sharedStop(),
    };
    emit();
    if (missing.length > 0) void readEvidence(clients[0], missing);
  }

  /** Tells the history which reports the findings refer to now; the answer: those to ask for. */
  function referredReports({ history, view }: LiveClient): number[] {
    if (history === null || view === null) return [];
    const findings = Array.isArray(view.findings) ? (view.findings as FindingRefs[]) : [];
    return history.refer(
      findings.flatMap((one) => [one, ...one.evidence_history]).flatMap((one) => one.sample_refs),
    );
  }

  let evidenceBusy = false;
  /**
   * The reports that a finding refers to, complete and from the server.  The points of the charts
   * are only a choice, so nothing is taken from them.
   */
  async function readEvidence(client: LiveClient, missing: readonly number[]): Promise<void> {
    const { history } = client;
    if (history === null || evidenceBusy) return;
    evidenceBusy = true;
    const { signal } = runAbort;
    try {
      // From the remembered place on, page by page, until the first missing one has passed.
      for (let after = history.placeOf(missing[0]), last = 0; last < missing[0];) {
        const found = await ask(
          `/sessions/${client.sessionId}/events?limit=${LIMITS.page}&after_event_id=${after}`,
          { headers: { Accept: 'application/json' }, signal },
          async (response) => {
            if (!response.ok) throw new Error('no page of events');
            const page = await readJson(response);
            return isObject(page) && Array.isArray(page.items) ? page.items.map(parseEvent) : [];
          },
        );
        // The server has no more: what is still missing cannot be shown, and is not asked again.
        if (found.length === 0) last = Infinity;
        for (const event of found) {
          if (event === null || event.session_id !== client.sessionId) throw new StrangeAnswer();
          after = event.event_id;
          if (event.sample === null) continue;
          last = event.sample.source_sequence;
          history.addEvidence(reportOf(event.sample));
        }
        if (last >= missing[0]) history.notThere(missing.filter((sequence) => sequence <= last));
      }
    } catch {
      /* asked again with the next state */
    }
    await new Promise((resolve) => setTimeout(resolve, EVIDENCE_MS));
    evidenceBusy = false;
    if (!signal.aborted && !disposed) publish();
  }

  async function readAll(until?: number): Promise<void> {
    const outcomes = await Promise.all(clients.map((client) => diagnostics(client, until)));
    if (outcomes.some((ok) => ok)) {
      if (outcomes.every((ok) => ok)) state = { ...state, error: null };
    }
    publish();
    // A run that has ended meanwhile needs nothing more from the other window.
    if (isElsewhere() && clients.every((client) => client.over)) void follow();
  }

  function outcome(
    vehicleId: string,
    result: CommandOutcome,
    reason: string | null,
  ): VehicleCommandResult {
    return { vehicleId, outcome: result, reason };
  }

  /**
   * A request that broke or got no answer: nobody knows whether the vehicle did it.  The
   * state is read before the page offers to repeat it.
   */
  async function notConfirmed(
    client: LiveClient,
    error: unknown,
    until: number,
  ): Promise<VehicleCommandResult> {
    if (clients.includes(client)) {
      await diagnostics(client, Math.max(until, ticks() + READ_AFTER_MS));
      publish();
    }
    return outcome(client.sessionId, 'not-confirmed', whyNot(error));
  }

  /** One command for the vehicles in `targets`, with its own result for each. */
  async function allVehicles(
    kind: 'play' | 'pause' | 'seekToEnd' | 'setSpeed',
    request: (client: LiveClient, until: number) => Promise<Reply>,
    value?: number,
    targets: LiveClient[] = clients,
    until: number = ticks() + ANSWER_MS,
  ): Promise<CommandResult> {
    const noticeBefore = noticeSeq;
    const failed = new Set<string>();
    const sentAt = new Map(targets.map((client) => [client.sessionId, timeOf(client)] as const));
    const results = await Promise.all(
      targets.map(async (client): Promise<VehicleCommandResult> => {
        try {
          const reply = await request(client, until);
          const readUntil = Math.max(until, ticks() + READ_AFTER_MS);
          if (reply.ok) {
            if (kind === 'play')
              pendingStarts = pendingStarts.filter((id) => id !== client.sessionId);
            await diagnostics(client, readUntil);
            wake(client.sessionId);
            publish();
            return outcome(client.sessionId, 'done', null);
          }
          await diagnostics(client, readUntil);
          publish();
          const unconfirmed = [502, 503, 504].includes(reply.status);
          if (unconfirmed) failed.add(client.sessionId);
          return outcome(client.sessionId, unconfirmed ? 'not-confirmed' : 'refused', reply.reason);
        } catch (error) {
          failed.add(client.sessionId);
          return notConfirmed(client, error, until);
        }
      }),
    );
    lastFailed = failed.size > 0 ? { kind, value, failed, sentAt } : null;
    lastCommandResults = results;
    if (results.some((r) => r.outcome === 'done') && noticeSeq === noticeBefore)
      state = { ...state, notice: null };
    publish();
    return results;
  }

  async function startPending(): Promise<CommandResult> {
    const ids = [...pendingStarts];
    const until = ticks() + ANSWER_MS;
    const results = await Promise.all(
      ids.map(async (id): Promise<VehicleCommandResult> => {
        const client = clients.find((item) => item.sessionId === id);
        if (client === undefined) return outcome(id, 'refused', 'The session is not in this run.');
        try {
          const init = { method: 'POST', headers: { Accept: 'application/json' } };
          const reply = await send(id, 'start', init, until);
          const readUntil = Math.max(until, ticks() + READ_AFTER_MS);
          if (reply.ok) {
            pendingStarts = pendingStarts.filter((item) => item !== id);
            await diagnostics(client, readUntil);
            wake(id);
            return outcome(id, 'done', null);
          }
          await diagnostics(client, readUntil);
          if ([502, 503, 504].includes(reply.status))
            return outcome(id, 'not-confirmed', reply.reason);
          pendingStarts = pendingStarts.filter((item) => item !== id);
          return outcome(id, 'refused', reply.reason);
        } catch (error) {
          return notConfirmed(client, error, until);
        }
      }),
    );
    const startFailed = new Set(
      results.filter((r) => r.outcome === 'not-confirmed').map((r) => r.vehicleId),
    );
    if (startFailed.size > 0) {
      const sentAt = new Map(ids.map((id) => [id, -1] as const));
      lastFailed = { kind: 'play', value: undefined, failed: startFailed, sentAt };
    }
    lastCommandResults = results;
    publish();
    return results;
  }

  async function openKnown(ids: readonly string[]): Promise<CommandResult> {
    knownIds = [...ids];
    clients = ids.map((id) => new LiveClient(id, oneVehicle));
    pendingStarts = [];
    state = { ...state, runIds: [...ids] };
    emit();
    return readKnown();
  }

  /** The run cannot be shown yet: say why, and read it again after a while. */
  function readLater(missing: LiveClient): void {
    const info = diagErrors.get(missing.sessionId);
    const error =
      info?.kind === 'not-found'
        ? oneVehicle
          ? 'There is no session with this address on this backend. It was deleted, or the address is wrong.'
          : 'This run does not exist on this backend.'
        : info?.kind === 'failed'
          ? `${info.message} Trying again.`
          : (info?.message ?? 'The backend could not be reached. Trying again.');
    state = { ...state, status: 'error', error, link: 'none' };
    emit();
    if (info?.kind !== 'not-found') scheduleAuto('read');
  }

  async function readKnown(): Promise<CommandResult> {
    await readAll();
    const missing = clients.find((client) => client.view === null);
    if (missing !== undefined) {
      readLater(missing);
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
          // Only a refusal says that nothing was created; everything else leaves it open.
          const refused = httpStatus !== undefined && httpStatus >= 400 && httpStatus < 500;
          state = {
            ...state,
            status: 'ready',
            error: null,
            notice: `${refused ? NOT_CREATED : PERHAPS_CREATED} ${clean}`,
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
    let answer: Reply & { body: unknown };
    try {
      const init = {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          Accept: 'application/json',
          'Idempotency-Key': attemptKey,
        },
        body: JSON.stringify({ speed: chosenSpeed }),
      };
      answer = await ask('/comparisons/50', init, async (response) => {
        const { ok, status } = response;
        if (!ok) return { ok, status, reason: await serverWords(response), body: null };
        // An answer that breaks off is a broken connection; one that is no JSON is not.
        const text = await response.text();
        try {
          return { ok, status, reason: null, body: JSON.parse(text) as unknown };
        } catch {
          return { ok: false, status, reason: null, body: null };
        }
      });
    } catch {
      return failCreate('The backend could not be reached. Trying again.', undefined);
    }
    if (!answer.ok) {
      return failCreate(
        answer.reason === null
          ? 'The comparison answer could not be read.'
          : `The backend answered ${answer.status}: ${answer.reason}`,
        answer.status,
      );
    }
    const { body } = answer;
    const ids = isObject(body) && Array.isArray(body.session_ids) ? body.session_ids : null;
    if (
      ids === null ||
      ids.length !== 3 ||
      ids.some((id) => typeof id !== 'string' || !UUID.test(id)) ||
      new Set(ids).size !== 3
    ) {
      return failCreate('The comparison did not name three different sessions.', answer.status);
    }
    attemptKey = null;
    createPending = false;
    clearAuto();
    if (replacing) {
      runAbort.abort();
      runAbort = new AbortController();
      stopFollowing('none');
      underWay.clear();
      diagErrors.clear();
      heardAt.clear();
      unsavedReport = null;
    }
    state = {
      ...state,
      error: null,
      notice: null,
      runIds: [...(ids as string[])],
      lastResults: null,
      lastCommand: null,
      lastMessageAt: null,
    };
    emit();
    knownIds = ids as string[];
    clients = knownIds.map((id) => new LiveClient(id));
    pendingStarts = [...knownIds];
    const starts = await inOrder('run', 'start', startPending);
    state = { ...state, lastResults: starts, lastCommand: 'Start' };
    await readAll();
    if (clients.some((client) => client.view !== null)) followAll();
    else readLater(clients[0]);
    return starts;
  }

  async function followOne(client: LiveClient, signal: AbortSignal): Promise<void> {
    const wait = new RetryWait();
    while (!signal.aborted && !client.finished()) {
      const beforeS = client.S;
      const beforeP = client.p;
      let response: Response;
      try {
        response = await ask(
          `/sessions/${client.sessionId}/stream?numbering=public-1&after=${client.p}`,
          { headers: { Accept: 'text/event-stream' }, signal },
          (opened) => opened,
        );
      } catch {
        if (signal.aborted) return;
        client.disconnect();
        publish();
        await diagnostics(client, undefined, signal);
        publish();
        if (client.S > beforeS || client.p > beforeP) wait.progress();
        await sleepFor(client.sessionId, wait.next() * 1000, signal);
        continue;
      }
      if (response.status === 204) {
        client.handle204();
        await response.body?.cancel();
        publish();
        await diagnostics(client, undefined, signal);
        publish();
        if (client.finished() || signal.aborted) return;
        if (client.S > beforeS || client.p > beforeP) wait.progress();
        await sleepFor(client.sessionId, wait.next() * 1000, signal);
        continue;
      }
      if (!response.ok) {
        await serverWords(response);
        client.disconnect();
        publish();
        await diagnostics(client, undefined, signal);
        publish();
        if (signal.aborted) return;
        if (client.S > beforeS || client.p > beforeP) wait.progress();
        await sleepFor(client.sessionId, wait.next() * 1000, signal);
        continue;
      }
      let stop: string | null = null;
      let shownAt = -Infinity;
      try {
        const body = response.body;
        if (body !== null) {
          for await (const message of readSse(body)) {
            if (signal.aborted) return;
            const word = client.handleMessage(message.event, message.data);
            if (word === 'snapshot') {
              const ok = await diagnostics(client, undefined, signal);
              if (!ok) client.drop();
              else {
                const after = client.afterSnapshot();
                if (after === 'unavailable') client.drop();
              }
            }
            if (word === null) heardAt.set(client, { at: ticks(), clock: Date.now() });
            // The first state comes after all events before it: the vehicle has caught up.
            if (word === null && message.event === 'state') behind.delete(client);
            // A long history comes in many small pieces, and not each of them is worth a picture.
            const reading = client.history !== null && client.p < client.S;
            if (word === null && reading && ticks() - shownAt < READING_MS) continue;
            shownAt = ticks();
            publish();
            if (word !== null && word !== 'snapshot') {
              stop = word;
              break;
            }
          }
        }
      } catch {
        /* the connection broke */
      }
      if (signal.aborted) return;
      client.disconnect();
      publish();
      if (stop === 'end' && client.finished()) return;
      await diagnostics(client, undefined, signal);
      publish();
      if (client.finished() || signal.aborted) return;
      if (client.S > beforeS || client.p > beforeP) wait.progress();
      await sleepFor(client.sessionId, wait.next() * 1000, signal);
      if (stop === 'end') return;
    }
  }

  /** The events of an ended vehicle that are still missing, page by page and without a stream. */
  async function readMissing(client: LiveClient, signal: AbortSignal): Promise<void> {
    const wait = new RetryWait();
    while (!signal.aborted && !client.finished()) {
      const before = client.p;
      try {
        await ask(
          `/sessions/${client.sessionId}/events?limit=${LIMITS.page}&after_event_id=${before}`,
          { headers: { Accept: 'application/json' }, signal },
          async (response) => {
            const page: unknown = response.ok ? await readJson(response) : null;
            const items = isObject(page) && Array.isArray(page.items) ? page.items : [];
            for (const item of items) if (client.event(item) !== null) break;
          },
        );
      } catch {
        /* asked again below */
      }
      if (signal.aborted) return;
      if (client.p > before) {
        wait.progress();
      } else {
        client.disconnect();
        publish();
        await sleepFor(client.sessionId, wait.next() * 1000, signal);
      }
    }
  }

  /** Stop what follows the run in this window.  Without streams no value stays current. */
  function stopFollowing(next: 'none' | 'elsewhere' | 'hidden'): void {
    followEpoch += 1;
    turn.leave();
    place = next;
    behind.clear();
    if (next === 'none') return;
    for (const client of clients) {
      if (client.finished()) continue;
      behind.add(client);
      client.disconnect();
    }
  }

  async function follow(onlyIfFree = false): Promise<void> {
    place = 'here';
    followEpoch += 1;
    const epoch = followEpoch;
    const run = clients;
    const all = (one: typeof followOne) => async (signal: AbortSignal) => {
      await Promise.all(run.map((client) => one(client, signal)));
    };
    // An ended run needs no streams, so it takes them from nobody.
    const taken = run.every((client) => client.over)
      ? await turn.alone(all(readMissing))
      : await turn.take(all(followOne), onlyIfFree);
    if (disposed || epoch !== followEpoch) return;
    if (taken) stopFollowing('elsewhere');
    else place = 'none';
    publish();
  }

  /** Follow the present run from this window; a hidden window waits until it is shown. */
  function followAll(): void {
    if (disposed || place !== 'none') return;
    if (browserWindow.visible()) {
      void follow();
    } else {
      stopFollowing('hidden');
      publish();
    }
  }

  /**
   * Read the state, then go on from the own position; meanwhile no value is current.  Reading
   * can take long, so `onlyIfFree` counts when it is done, not when it began.
   */
  async function resume(onlyIfFree = false): Promise<void> {
    place = 'here';
    followEpoch += 1;
    const epoch = followEpoch;
    publish();
    await readAll();
    if (!disposed && epoch === followEpoch) await follow(onlyIfFree);
  }

  const isElsewhere = (): boolean => place === 'elsewhere';
  const unwatch = browserWindow.watch({
    shown: () => {
      if (place === 'hidden') void resume();
    },
    hidden: () => {
      if (place === 'none') return;
      stopFollowing('hidden');
      publish();
    },
    // Using a window takes the streams only when no other window has them.
    used: () => {
      if (!isElsewhere()) return;
      void turn.free().then((free) => {
        if (free && isElsewhere()) void resume(true);
      });
    },
  });

  function mergeResults(results: CommandResult): CommandResult {
    const byId = new Map(results.map((result) => [result.vehicleId, result] as const));
    return clients.map(
      (client) => byId.get(client.sessionId) ?? outcome(client.sessionId, 'done', null),
    );
  }

  /** What is under way for each control, and what was pressed last meanwhile. */
  const underWay = new Map<'run' | 'speed', { now: Press; next: Press | null }>();

  /**
   * Requests can overtake each other, and then three vehicles go on differently.  So the
   * presses of one control, and the starts of a new run, are carried out one after another; of those that wait only the
   * last one counts, and the others share its result.
   */
  function inOrder(
    control: 'run' | 'speed',
    what: string,
    go: () => Promise<CommandResult>,
  ): Promise<CommandResult> {
    const busy = underWay.get(control);
    if (busy?.now.what === what) {
      busy.next?.tell(busy.now.done);
      busy.next = null;
      return busy.now.done;
    }
    if (busy?.next?.what === what) return busy.next.done;
    let tell: Press['tell'] = () => undefined;
    const done = new Promise<CommandResult>((resolve) => (tell = resolve));
    const press: Press = { what, go, done, tell };
    if (busy === undefined) {
      void carryOut(control, press);
    } else {
      busy.next?.tell(done);
      busy.next = press;
    }
    return done;
  }

  async function carryOut(control: 'run' | 'speed', first: Press): Promise<void> {
    const turn: { now: Press; next: Press | null } = { now: first, next: null };
    underWay.set(control, turn);
    for (let press: Press | null = first; press !== null;) {
      const result: Promise<CommandResult> = press.go();
      await result.catch(() => undefined);
      const { tell }: Press = press;
      press = turn.next;
      // Whoever hears of the result may press again at once, so the turn is given on before.
      // A new run has begun with a turn of its own.
      if (press === null && underWay.get(control) === turn) underWay.delete(control);
      if (press !== null) Object.assign(turn, { now: press, next: null });
      tell(result);
    }
  }

  /**
   * The vehicles at the shared stop, and those of the run that have not reached it.  Where the stop
   * is says a vehicle that the server has paused there: its own virtual time.
   */
  function atSharedStop(): { simMs: number; there: LiveClient[]; missing: LiveClient[] } | null {
    const there = clients.filter(({ view }) => view?.session.pause_reason === 'BARRIER');
    if (there.length === 0) return null;
    const simMs = timeOf(there[0]);
    const missing = clients.filter(
      (client) =>
        client.view !== null &&
        !TERMINAL.has(client.view.session.runner_state) &&
        timeOf(client) < simMs,
    );
    return missing.length === 0 ? null : { simMs, there, missing };
  }

  /** What the page says about it: not while all are just arriving, one after the other. */
  function sharedStop(): SharedStop | null {
    const stop = atSharedStop();
    if (stop === null) return null;
    const coming = stop.missing.some((one) => one.view?.session.runner_state === 'RUNNING');
    if (coming && !lastCommandResults?.some((one) => one.outcome === 'waiting')) return null;
    const missing = stop.missing.map((one) => String(one.view?.session.synthetic_code));
    return { sim_ms: stop.simMs, missing, coming };
  }

  function command(
    kind: 'play' | 'pause' | 'seekToEnd' | 'setSpeed',
    speed?: number,
    repeated?: LiveClient[],
    sentAt?: ReadonlyMap<string, number>,
    wait = true,
  ): Promise<CommandResult> {
    if (clients.length === 0) return kind === 'play' ? startComparison() : Promise.resolve([]);
    const run = clients;
    return inOrder(
      kind === 'setSpeed' ? 'speed' : 'run',
      `${kind} ${speed ?? ''} ${repeated === undefined ? '' : 'repeated'} ${wait ? '' : 'all'}`,
      // Meanwhile a new run may have taken the place of the one that was meant.
      async () => (run === clients ? commandNow(kind, speed, repeated, sentAt, wait) : []),
    );
  }

  async function commandNow(
    kind: 'play' | 'pause' | 'seekToEnd' | 'setSpeed',
    speed?: number,
    repeated?: LiveClient[],
    sentAt?: ReadonlyMap<string, number>,
    wait = true,
  ): Promise<CommandResult> {
    lastFailed = null;
    unsavedReport = null;
    const until = ticks() + ANSWER_MS;
    const targets = repeated ?? clients;
    if (repeated !== undefined || clients.some((client) => client.stale || client.view === null)) {
      await readAll(until);
      // Before a repetition the state has to be known: the command may have been carried out.
      const unread = targets
        .map((client) => diagErrors.get(client.sessionId)?.kind)
        .find((why) => (repeated === undefined ? why === 'no-answer' : why !== undefined));
      if (unread !== undefined) {
        // Without the state nobody knows what may be sent, so nothing was sent.
        const failed = new Set(targets.map((client) => client.sessionId));
        lastFailed = { kind, value: speed, failed, unsent: repeated === undefined, sentAt };
        const reason =
          unread === 'no-answer'
            ? NO_ANSWER
            : unread === 'unreachable'
              ? NOT_REACHED
              : 'The state could not be read.';
        lastCommandResults = mergeResults(
          targets.map((client) => outcome(client.sessionId, 'not-confirmed', reason)),
        );
        return lastCommandResults;
      }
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
          send(
            client.sessionId,
            'speed',
            {
              method: 'PATCH',
              headers: { 'content-type': 'application/json', Accept: 'application/json' },
              body: JSON.stringify({ speed: value }),
            },
            until,
          ),
        value,
        targets,
        until,
      ).then((results) => mergeResults(results));
    }
    const pre = new Map<string, VehicleCommandResult>();
    const eligible: LiveClient[] = [];
    const anyCreated = clients.some((client) => client.view?.session.runner_state === 'CREATED');
    const playTargets =
      kind === 'play' && anyCreated && repeated === undefined
        ? clients.filter((client) => client.view?.session.runner_state === 'CREATED')
        : null;
    // The comparison at the shared stop needs all of them there, so nobody leaves it before.
    const waiting =
      kind === 'play' && repeated === undefined && wait ? (atSharedStop()?.there ?? []) : [];
    for (const client of clients) {
      if (playTargets !== null && !playTargets.includes(client)) continue;
      if (!targets.includes(client)) continue;
      if (waiting.includes(client)) {
        pre.set(client.sessionId, outcome(client.sessionId, 'waiting', AT_STOP));
        continue;
      }
      const runner = client.view?.session.runner_state;
      if (runner === undefined) {
        pre.set(client.sessionId, outcome(client.sessionId, 'refused', 'does not run'));
        continue;
      }
      // Only the answer was lost: the vehicle is where the command wanted it, or it has run
      // since then and was stopped again.  A second Play would take it past that stop.
      const ranSince =
        runner === 'OPERATOR_PAUSED' &&
        timeOf(client) > (sentAt?.get(client.sessionId) ?? Infinity);
      if (
        repeated !== undefined &&
        (kind === 'pause'
          ? PAUSED.has(runner)
          : kind === 'play' && (runner === 'RUNNING' || ranSince))
      ) {
        pre.set(client.sessionId, outcome(client.sessionId, 'done', null));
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
        const word = wait ? 'refused' : 'done';
        pre.set(client.sessionId, outcome(client.sessionId, word, 'is already running'));
        continue;
      }
      if (kind === 'seekToEnd' && runner === 'CREATED') {
        pre.set(client.sessionId, outcome(client.sessionId, 'refused', 'does not run'));
        continue;
      }
      eligible.push(client);
    }
    const sendFor = (client: LiveClient): Promise<Reply> => {
      const runner = client.view?.session.runner_state ?? '';
      const verb =
        kind === 'pause'
          ? 'pause'
          : runner === 'CREATED'
            ? 'start'
            : PAUSED.has(runner)
              ? 'resume'
              : null;
      if (verb === null) return Promise.resolve({ ok: true, status: 200, reason: null });
      return send(client.sessionId, verb, { method: 'POST' }, until);
    };
    return allVehicles(kind, sendFor, undefined, eligible, until).then((results) => {
      if (playTargets !== null) return results;
      const byId = new Map([
        ...pre,
        ...results.map((result) => [result.vehicleId, result] as const),
      ]);
      const full = clients.map(
        (client) => byId.get(client.sessionId) ?? outcome(client.sessionId, 'done', null),
      );
      lastCommandResults = full;
      publish();
      return full;
    });
  }

  async function startVehicle(vehicleId: string): Promise<CommandResult> {
    const target = clients.find((client) => client.sessionId === vehicleId);
    if (target === undefined) return [];
    const result = await inOrder('run', `start ${vehicleId}`, () =>
      allVehicles(
        'play',
        (client, until) => send(client.sessionId, 'start', { method: 'POST' }, until),
        undefined,
        [target],
      ),
    );
    state = { ...state, lastResults: result, lastCommand: 'Start' };
    publish();
    return result;
  }

  /**
   * The report of one vehicle as a file.  It can be made at any time: it names its own
   * moment, and while the run goes on it says that the simulation is not over.
   */
  async function saveReport(vehicleId: string, format: ReportFormat): Promise<CommandResult> {
    const client = clients.find((item) => item.sessionId === vehicleId);
    if (client === undefined) return [];
    lastFailed = null;
    unsavedReport = null;
    const code = String(client.view?.session.synthetic_code ?? vehicleId);
    try {
      const reply = await ask(
        `/sessions/${vehicleId}/report?format=${format}`,
        { headers: { Accept: REPORT_TYPES[format] } },
        async (response) => ({
          status: response.status,
          text: response.ok ? await response.text() : await serverWords(response),
        }),
      );
      if (reply.status >= 400) {
        const unconfirmed = [502, 503, 504].includes(reply.status);
        if (unconfirmed) unsavedReport = { vehicleId, format };
        return [outcome(vehicleId, unconfirmed ? 'not-confirmed' : 'refused', reply.text)];
      }
      // A sign-in page that repeats the address names the vehicle too, but no cutoff.
      if (!reply.text.includes(vehicleId) || timeIn(reply.text, 'cutoff') === null)
        return [outcome(vehicleId, 'refused', 'The answer is not the report of this vehicle.')];
      const name = reportName(code, reply.text, format);
      browserWindow.save(name, new Blob([reply.text], { type: REPORT_TYPES[format] }));
      return [outcome(vehicleId, 'done', `saved as ${name}`)];
    } catch (error) {
      unsavedReport = { vehicleId, format };
      return [outcome(vehicleId, 'not-confirmed', whyNot(error))];
    }
  }

  function startComparison(): Promise<CommandResult> {
    if (creating !== null) return creating;
    // One vehicle is only looked at: whatever is pressed, no new run comes of it.
    const openAddress = sessionIds !== undefined && (oneVehicle || !usedSessionIds);
    if (openAddress) usedSessionIds = true;
    creating = (openAddress ? openKnown(sessionIds ?? []) : create()).finally(() => {
      creating = null;
    });
    return creating;
  }

  function retry(): Promise<CommandResult> {
    if (disposed) return Promise.resolve([]);
    if (unsavedReport !== null) return saveReport(unsavedReport.vehicleId, unsavedReport.format);
    if (lastFailed !== null) {
      const failed = lastFailed;
      lastFailed = null;
      if (failed.unsent) return command(failed.kind, failed.value);
      const targets = clients.filter((client) => failed.failed.has(client.sessionId));
      const previous = lastCommandResults ?? [];
      return command(failed.kind, failed.value, targets, failed.sentAt).then((repeated) => {
        if (clients.some((client) => client.view !== null)) followAll();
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
        const results = await inOrder('run', 'start', startPending);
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
    playWithoutWaiting: () => command('play', undefined, undefined, undefined, false),
    retry,
    startVehicle,
    saveReport,
    dismissNotice: () => {
      if (state.notice) {
        state = { ...state, notice: null };
        emit();
      }
    },
    dispose(): void {
      disposed = true;
      clearAuto();
      unwatch();
      turn.leave();
      runAbort.abort();
      listeners.clear();
    },
    startComparison,
    continueHere: () => {
      if (isElsewhere()) void resume();
    },
  };
}
