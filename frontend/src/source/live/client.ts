/**
 * The live stream client, ported from `backend/tests/live_client.py`.
 *
 * Two stores and two positions:
 *   view    the last authoritative Snapshot, replaced as a whole; S = its last_event_id
 *   history chart and log rings (1,200 points, 500 log lines); p = everything up to p seen
 *   staging events beyond S wait for their state; at most 256
 *
 * A view is never shown as current while the link is not live (`stale` / `link`).  An
 * answer of the wrong shape is refused before it can reach either store.
 */

import type {
  ChartPoint,
  ClockMessage,
  LiveEvent,
  LiveSample,
  LiveSnapshot,
  LiveState,
  LogEntry,
} from './types';
import { History } from './history';
import { reportOf } from './read';
import { parseClock, parseEvent, parseSnapshot } from './validate';

export const LIMITS = {
  stage: 256,
  points: 1200,
  log: 500,
  page: 200,
  firstWait: 1,
  longestWait: 30,
} as const;

export class InvalidAnswer extends Error {}

export class LiveClient {
  readonly sessionId: string;
  view: LiveSnapshot | null = null;
  S = 0;
  T = -1;
  p = 0;
  stage: LiveEvent[] = [];
  chart: ChartPoint[] = [];
  /** The delivered samples of the seen telemetry events, for the live cards' history. */
  samples: LiveSample[] = [];
  log: LogEntry[] = [];
  hole: readonly [number, number] | null = null;
  /** Reports of the beginning are not here: passed over, or given up for newer ones. */
  beginningLeftOut = false;
  stale = false;
  over = false;
  done = false;
  /** True after the 256th waiting event: the caller asks `/diagnostics` once. */
  snapshotNeeded = false;

  /** Only for one vehicle in detail: everything from its first event, in a limited space. */
  readonly history: History | null;

  constructor(sessionId: string, whole = false) {
    this.sessionId = String(sessionId);
    this.history = whole ? new History() : null;
  }

  get link(): 'live' | 'reconnecting' {
    return this.stale ? 'reconnecting' : 'live';
  }

  /** The last view is current only while the link is live. */
  get viewCurrent(): boolean {
    return this.view !== null && !this.stale;
  }

  /** Reconnect deliberately: the old view must no longer read as current. */
  disconnect(): void {
    this.stale = true;
  }

  /** An ended session answered 204: the old view is not current; read the state first. */
  handle204(): void {
    this.disconnect();
  }

  /** `state` (or `/diagnostics`): one validated Snapshot, or throw. */
  show(raw: unknown): void {
    const parsed = parseSnapshot(raw);
    if (parsed === null) throw new InvalidAnswer('snapshot does not fit');
    if (parsed.session.id !== this.sessionId)
      throw new InvalidAnswer('snapshot of another session');
    if (
      parsed.last_event_id < this.S ||
      (parsed.last_event_id === this.S && parsed.evaluated_sim_ms < this.T)
    ) {
      return;
    }
    this.view = parsed;
    this.S = parsed.last_event_id;
    this.T = parsed.evaluated_sim_ms;
    this.over =
      parsed.session.runner_state === 'FINISHED' || parsed.session.runner_state === 'CANCELLED';
    while (this.stage.length > 0 && this.stage[0].event_id <= this.S) {
      const event = this.stage.shift();
      if (event !== undefined) this.fact(event);
    }
    this.snapshotNeeded = this.stage.length >= LIMITS.stage;
  }

  /** A `state` message: invalid means drop staging and stay reconnecting. */
  applyState(raw: unknown): boolean {
    try {
      this.show(raw);
      this.stale = false;
      return true;
    } catch {
      this.drop();
      return false;
    }
  }

  /** State first, then history.  Returns false when the snapshot is refused. */
  recover(raw: unknown): boolean {
    this.stale = true;
    try {
      this.show(raw);
      this.stale = false;
    } catch {
      return false;
    }
    if (this.history === null && this.S - this.p > LIMITS.points) {
      this.beginningLeftOut = true;
      this.hole = [this.hole === null ? this.p : this.hole[0], this.S - LIMITS.points];
      this.chart = [];
      this.samples = [];
      this.log = [];
      this.stage = [];
      this.p = this.S - LIMITS.points;
    }
    return true;
  }

  private fact(event: LiveEvent): void {
    if (event.event_id !== this.p + 1) throw new InvalidAnswer('a fact must be the next number');
    this.p += 1;
    if (this.history !== null) {
      const { event_id, event_type, sim_ms, payload, sample } = event;
      const report = sample === null ? null : reportOf(sample);
      this.history.add({ event_id, event_type, sim_ms, payload }, report);
      // The cards need the last report only; all others are in the history.
      if (sample !== null) this.samples = [sample];
      return;
    }
    this.log.push([event.event_id, event.event_type, event.sim_ms]);
    if (this.log.length > LIMITS.log) this.log.splice(0, this.log.length - LIMITS.log);
    const sample = event.sample;
    if (sample !== null) {
      this.chart.push([
        sample.source_sequence,
        sample.source_sim_ms,
        sample.retained_bytes,
        sample.displayed_progress_pct,
        sample.throughput_mbps,
      ]);
      this.samples.push(sample);
      if (this.chart.length > LIMITS.points)
        this.chart.splice(0, this.chart.length - LIMITS.points);
      if (this.samples.length > LIMITS.points) this.beginningLeftOut = true;
      if (this.samples.length > LIMITS.points)
        this.samples.splice(0, this.samples.length - LIMITS.points);
    }
  }

  /**
   * A `session_event`.  `null` means go on; a word means end the connection now.
   * A full staging area returns `snapshot`: the caller calls `recover(snapshot)` once.
   */
  event(raw: unknown): 'foreign' | 'hole' | 'invalid' | 'snapshot' | null {
    if (typeof raw !== 'object' || raw === null) return 'invalid';
    const e = raw as Record<string, unknown>;
    const n = e.event_id;
    if (typeof n !== 'number' || !Number.isInteger(n)) return 'invalid';
    if (e.session_id !== this.sessionId) return 'foreign';
    if (n <= this.p || (this.stage.length > 0 && n <= this.stage[this.stage.length - 1].event_id))
      return null;
    if (n !== this.p + this.stage.length + 1) return 'hole';
    const event = parseEvent(raw);
    if (event === null || !this.readable(event)) return 'invalid';
    if (n <= this.S) {
      this.fact(event);
      return null;
    }
    this.stage.push(event);
    if (this.stage.length < LIMITS.stage) return null;
    this.snapshotNeeded = true;
    return 'snapshot';
  }

  /** The history takes complete reports only. */
  private readable(event: LiveEvent): boolean {
    if (this.history === null || event.sample === null) return true;
    try {
      reportOf(event.sample);
      return true;
    } catch {
      return false;
    }
  }

  /** After `recover` on a full staging area: continue, or drop and reconnect. */
  afterSnapshot(): 'unavailable' | null {
    this.snapshotNeeded = false;
    if (this.stage.length < LIMITS.stage) return null;
    this.drop();
    return 'unavailable';
  }

  /** Everything waiting is dropped; the server keeps it and p stays. */
  drop(): void {
    this.stage = [];
    this.stale = true;
    this.snapshotNeeded = false;
  }

  /** A `clock` may move the shown view only forward, and only for the shown position. */
  clock(raw: unknown): boolean {
    const d: ClockMessage | null = parseClock(raw);
    if (d === null) return false;
    if (d.session_id !== this.sessionId) return false;
    if (d.last_event_id !== this.S || d.sim_ms <= this.T) return true;
    this.T = d.sim_ms;
    if (this.view !== null) {
      this.view = {
        ...this.view,
        evaluated_sim_ms: this.T,
        session: { ...this.view.session, sim_ms: this.T, achieved_speed: d.achieved_speed },
        evidence: { ...this.view.evidence, age_ms: d.age_ms },
      };
    }
    return true;
  }

  /** One SSE message.  Returns a stop word, or null to continue. */
  handleMessage(kind: string | undefined, data: unknown): string | null {
    if (kind === undefined || kind === null || kind === 'retry') return null;
    switch (kind) {
      case 'session_event': {
        const stop = this.event(data);
        if (stop === null) return null;
        if (stop === 'snapshot') return 'snapshot';
        if (stop === 'invalid' || stop === 'foreign' || stop === 'hole') this.drop();
        this.stale = true;
        return stop;
      }
      case 'state': {
        if (this.applyState(data)) return null;
        return 'wrong state';
      }
      case 'clock': {
        if (this.clock(data)) return null;
        this.drop();
        return 'invalid';
      }
      case 'keepalive':
        return data === null || data === undefined || typeof data === 'object' ? null : 'invalid';
      case 'resync':
        this.disconnect();
        return 'resync';
      case 'end':
        return 'end';
      default:
        this.drop();
        return 'invalid';
    }
  }

  finished(): boolean {
    return this.view !== null && this.over && this.p === this.S;
  }

  state(): LiveState {
    return {
      view: this.view,
      S: this.S,
      T: this.T,
      p: this.p,
      stage: this.stage.map((e) => e.event_id),
      chart: [...this.chart],
      log: [...this.log],
      hole: this.hole,
      stale: this.stale,
      over: this.over,
    };
  }
}

/** The public API prefix is kept here so the build test can look for it. */
export const LIVE_API_PREFIX = '/api/v1';
