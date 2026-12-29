/**
 * Messages of the event stream, as the backend sends them.
 * Everything arriving over the wire is `unknown` until validate.ts accepts it.
 */

export const RUNNER_STATES = [
  'CREATED',
  'RUNNING',
  'OPERATOR_PAUSED',
  'RESTART_PAUSED',
  'FINISHED',
  'CANCELLED',
] as const;
export type RunnerState = (typeof RUNNER_STATES)[number];

export const EVENT_TYPES = [
  'SESSION_CREATED',
  'SESSION_STARTED',
  'SESSION_PAUSED',
  'SESSION_RESUMED',
  'SPEED_CHANGED',
  'RESTART_PAUSED',
  'SESSION_FINISHED',
  'SESSION_CANCELLED',
  'RESOURCE_LIMIT',
  'TELEMETRY_RECEIVED',
  'FINDING_OPENED',
  'FINDING_SUSPENDED',
  'FINDING_RESUMED',
  'FINDING_RECOVERED',
  'FINDING_ENDED_UNRESOLVED',
  'ASSESSMENT_CHANGED',
] as const;
export type EventType = (typeof EVENT_TYPES)[number];

export type LinkState = 'live' | 'reconnecting';

export interface LiveSession {
  id: string;
  event_numbering: 'public-1';
  runner_state: RunnerState;
  sim_ms: number;
  achieved_speed: number | null;
  last_event_id: number;
  [key: string]: unknown;
}

export interface LiveSnapshot {
  session: LiveSession;
  evaluated_sim_ms: number;
  last_event_id: number;
  evidence: { age_ms: number | null; [key: string]: unknown };
  [key: string]: unknown;
}

export interface LiveSample {
  source_sequence: number;
  source_sim_ms: number;
  delivered_sim_ms: number;
  retained_bytes: number;
  displayed_progress_pct: string;
  throughput_mbps: string;
  [key: string]: unknown;
}

export interface LiveEvent {
  session_id: string;
  event_id: number;
  sim_ms: number;
  event_type: EventType;
  schema_version: 1 | 2;
  payload: { [key: string]: unknown };
  sample: LiveSample | null;
  [key: string]: unknown;
}

export interface ClockMessage {
  session_id: string;
  last_event_id: number;
  sim_ms: number;
  achieved_speed: number | null;
  age_ms: number | null;
}

export type ChartPoint = readonly [
  source_sequence: number,
  source_sim_ms: number,
  retained_bytes: number,
  displayed_progress_pct: string,
  throughput_mbps: string,
];

export type LogEntry = readonly [event_id: number, event_type: string, sim_ms: number];

/** The two stores and the two positions, in the shape the equality test compares. */
export interface LiveState {
  view: LiveSnapshot | null;
  S: number;
  T: number;
  p: number;
  stage: readonly number[];
  chart: readonly ChartPoint[];
  log: readonly LogEntry[];
  hole: readonly [number, number] | null;
  stale: boolean;
  over: boolean;
}
