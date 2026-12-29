import { EVENT_TYPES, RUNNER_STATES } from './types';
import type { ClockMessage, LiveEvent, LiveSample, LiveSnapshot } from './types';

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
function text(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0;
}
function num(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}
function int(value: unknown): value is number {
  return num(value) && Number.isInteger(value);
}
function count(value: unknown): value is number {
  return int(value) && value >= 0;
}
function positive(value: unknown): value is number {
  return int(value) && value >= 1;
}
/** A `Sample`: checked before a point can enter the chart ring. */
export function parseSample(value: unknown): LiveSample | null {
  if (!record(value)) return null;
  if (
    !positive(value.source_sequence) ||
    !count(value.source_sim_ms) ||
    !count(value.delivered_sim_ms) ||
    !count(value.retained_bytes) ||
    !text(value.displayed_progress_pct) ||
    !text(value.throughput_mbps)
  ) {
    return null;
  }
  return value as unknown as LiveSample;
}

/** An Event of `GET /events` or of a `session_event` message. */
export function parseEvent(value: unknown): LiveEvent | null {
  if (!record(value)) return null;
  if (
    !text(value.session_id) ||
    !positive(value.event_id) ||
    !count(value.sim_ms) ||
    !text(value.event_type) ||
    !(EVENT_TYPES as readonly string[]).includes(value.event_type) ||
    (value.schema_version !== 1 && value.schema_version !== 2) ||
    !record(value.payload)
  ) {
    return null;
  }
  if (value.event_type === 'TELEMETRY_RECEIVED') {
    if (parseSample(value.sample) === null) return null;
  } else if (value.sample !== null && value.sample !== undefined) {
    return null;
  }
  if (value.event_type === 'TELEMETRY_RECEIVED' && value.sample === undefined) return null;
  return value as unknown as LiveEvent;
}

/** `state`: the complete Snapshot.  Checks every field the client uses. */
export function parseSnapshot(value: unknown): LiveSnapshot | null {
  if (!record(value)) return null;
  const session = value.session;
  if (!record(session)) return null;
  if (
    !text(session.id) ||
    session.event_numbering !== 'public-1' ||
    typeof session.runner_state !== 'string' ||
    !(RUNNER_STATES as readonly string[]).includes(session.runner_state) ||
    !count(session.sim_ms) ||
    (session.achieved_speed !== null && !num(session.achieved_speed)) ||
    !count(session.last_event_id) ||
    !count(value.evaluated_sim_ms) ||
    !count(value.last_event_id) ||
    !record(value.evidence) ||
    (value.evidence.age_ms !== null && !count(value.evidence.age_ms))
  ) {
    return null;
  }
  if (session.last_event_id !== value.last_event_id || session.sim_ms !== value.evaluated_sim_ms) {
    return null;
  }
  return value as unknown as LiveSnapshot;
}

/** `clock`: only the four values that may move while nothing else changed. */
export function parseClock(value: unknown): ClockMessage | null {
  if (!record(value)) return null;
  if (
    !text(value.session_id) ||
    !count(value.last_event_id) ||
    !count(value.sim_ms) ||
    (value.achieved_speed !== null && !num(value.achieved_speed)) ||
    (value.age_ms !== null && !count(value.age_ms))
  ) {
    return null;
  }
  return value as unknown as ClockMessage;
}
