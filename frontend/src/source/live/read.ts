/**
 * Read the live technician snapshot into the vehicle shape the page shows.
 *
 * Nothing here decides a diagnosis: summary, assessment, checks and findings are the
 * server's values.  A field that a card needs is checked; when it is absent the reader
 * stops with an error naming the field instead of filling in a value.
 */

import type {
  CheckView,
  DeliveredReport,
  DetailReading,
  DiagnosticResultView,
  FindingView,
  ObservedOutcome,
  RecordedReport,
  VehicleAtPosition,
  VehicleDetail,
  VehicleReadings,
  VehicleView,
} from '@/contracts';
import type { LiveClient } from './client';
import type { LiveSample, LiveSnapshot } from './types';

export class MissingField extends Error {}

const READING_STATES = ['CURRENT', 'UNKNOWN', 'NOT_APPLICABLE', 'NOT_REPORTED'] as const;
const STAGES = [
  'IDLE',
  'UPDATE_AVAILABLE',
  'PRECHECK',
  'CONNECTING',
  'DOWNLOADING',
  'TRANSFER_PAUSED',
  'RETRY_WAIT',
  'VERIFYING',
  'READY_TO_INSTALL',
  'INSTALLING',
  'POST_INSTALL_CHECK',
  'COMPLETED',
  'FAILED',
  'CANCELLED',
] as const;
const SUMMARY = [
  'CONFIRMED_FAILURE',
  'INSUFFICIENT_EVIDENCE',
  'ABNORMAL_OBSERVATION',
  'NORMAL_OPERATION',
] as const;
const ASSESSMENT = ['ABNORMAL', 'NORMAL_SUPPORTED', 'OBSERVING', 'UNKNOWN'] as const;
const GRADES = ['STRONG', 'MODERATE', 'LIMITED', 'INSUFFICIENT'] as const;
const CHECK_CODES = [
  'TELEMETRY_STALE',
  'EXCESSIVE_RETRIES',
  'DOWNLOAD_STALLED',
  'NETWORK_THROUGHPUT_LOW',
  'PROGRESS_REPORTING_MISMATCH',
  'FINAL_REPORT',
  'COVERAGE',
] as const;
const CHECK_RESULTS = [
  'PASSED',
  'PENDING',
  'FAILED',
  'NOT_COMPLETED',
  'UNAVAILABLE',
  'NOT_APPLICABLE',
  'NO_MONITOR',
] as const;
const CHECK_REASONS = [
  'CONDITION_FALSE',
  'CONDITION_HOLDS',
  'FINDING_OPEN',
  'WINDOW_FILLING',
  'FIRST_REPORT_AFTER_GAP',
  'BYTES_FELL',
  'NO_TRANSFER',
  'INTERVAL_WITHOUT_BYTES',
  'RETRIES_PARTLY_UNSEEN',
  'NO_REPORT_YET',
  'REPORTS_STALE',
  'NOT_CONNECTED',
  'OTHER_STAGE',
  'PACKAGE_COMPLETE',
  'RUN_ENDED',
  'STAGE_WITHOUT_RULE',
  'CONNECTION_LOST_WITHOUT_RULE',
  'PACKAGE_COMPLETE_WITHOUT_RULE',
  'DISPLAY_AHEAD_WITHOUT_RULE',
  'PATTERN_WITHOUT_RULE',
  'REPORTED_COMPLETED',
  'REPORTED_FAILED',
  'REPORTED_CANCELLED',
] as const;
const CLASSIFICATIONS = ['OBSERVED_SYMPTOM', 'POSSIBLE_CONTRIBUTOR', 'OBSERVABILITY_GAP'] as const;
const SEVERITIES = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO'] as const;
const FINDING_STATUSES = ['OPEN', 'SUSPENDED', 'RESOLVED', 'ENDED_UNRESOLVED'] as const;
const FINDING_CODES = [
  'TELEMETRY_STALE',
  'DOWNLOAD_STALLED',
  'NETWORK_THROUGHPUT_LOW',
  'PROGRESS_REPORTING_MISMATCH',
  'EXCESSIVE_RETRIES',
  'VERIFICATION_FAILED',
] as const;
const MISSING = ['NOT_STARTED', 'NOT_RECORDED', 'RUN_ENDED'] as const;
const RESOLUTIONS = ['RECOVERED', 'ENDED_UNRESOLVED'] as const;
const PHASES = [
  'FINDING_OPENED',
  'FINDING_SUSPENDED',
  'FINDING_RESUMED',
  'FINDING_RECOVERED',
  'FINDING_ENDED_UNRESOLVED',
] as const;

function oneOf<T extends string>(value: unknown, allowed: readonly T[], path: string): T {
  if (typeof value !== 'string' || !(allowed as readonly string[]).includes(value)) {
    throw new MissingField(`The snapshot has an invalid ${path}.`);
  }
  return value as T;
}

function rec(value: unknown, path: string): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new MissingField(`The snapshot is missing ${path}.`);
  }
  return value as Record<string, unknown>;
}
function str(value: unknown, path: string): string {
  if (typeof value !== 'string') throw new MissingField(`The snapshot is missing ${path}.`);
  return value;
}
function num(value: unknown, path: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    throw new MissingField(`The snapshot is missing ${path}.`);
  }
  return value;
}
function integer(value: unknown, path: string): number {
  const n = num(value, path);
  if (!Number.isInteger(n)) throw new MissingField(`The snapshot has an invalid ${path}.`);
  return n;
}
function bool(value: unknown, path: string): boolean {
  if (typeof value !== 'boolean') throw new MissingField(`The snapshot is missing ${path}.`);
  return value;
}
function list(value: unknown, path: string): unknown[] {
  if (!Array.isArray(value)) throw new MissingField(`The snapshot is missing ${path}.`);
  return value;
}
function maybeNum(value: unknown, path: string): number | null {
  if (value === null || value === undefined) return null;
  return num(value, path);
}
interface Reading {
  state: string;
  value: unknown;
  last: Record<string, unknown> | null;
  atSimMs: number | null;
}

function reading(readings: Record<string, unknown>, key: string): Reading {
  const raw = rec(readings[key], `readings.${key}`);
  const state = oneOf(raw.state, READING_STATES, `readings.${key}.state`);
  const value = raw.value;
  let last: Record<string, unknown> | null = null;
  if (raw.last !== null && raw.last !== undefined) last = rec(raw.last, `readings.${key}.last`);
  const at = raw.at_sim_ms;
  return {
    state,
    value,
    last,
    atSimMs: at === null || at === undefined ? null : integer(at, `readings.${key}.at_sim_ms`),
  };
}

/** The value a card shows: current when the reading is current, otherwise the last known one. */
function shown(r: Reading, path: string): unknown {
  if (r.state === 'CURRENT') return r.value;
  if (r.last === null) throw new MissingField(`The snapshot is missing the last ${path}.`);
  return r.last.value;
}

function shownString(r: Reading, path: string): string {
  return str(shown(r, path), path);
}
function shownInteger(r: Reading, path: string): number {
  return integer(shown(r, path), path);
}
function shownBool(r: Reading, path: string): boolean {
  return bool(shown(r, path), path);
}

function checkList(value: unknown, path: string): CheckView[] {
  return list(value, path).map((item, index) => {
    const c = rec(item, `${path}[${index}]`);
    return {
      code: oneOf(c.code, CHECK_CODES, `${path}[${index}].code`),
      result: oneOf(c.result, CHECK_RESULTS, `${path}[${index}].result`),
      reason_code: oneOf(c.reason_code, CHECK_REASONS, `${path}[${index}].reason_code`),
      reason: str(c.reason, `${path}[${index}].reason`),
      window_start_sim_ms: maybeNum(c.window_start_sim_ms, `${path}[${index}].window_start_sim_ms`),
      required_ms: maybeNum(c.required_ms, `${path}[${index}].required_ms`),
      occurrence_id:
        c.occurrence_id === null ? null : str(c.occurrence_id, `${path}[${index}].occurrence_id`),
    };
  });
}

function findingList(value: unknown, path: string): FindingView[] {
  return list(value, path).map((item, index) => {
    const f = rec(item, `${path}[${index}]`);
    return {
      occurrence_id: str(f.occurrence_id, `${path}[${index}].occurrence_id`),
      code: oneOf(f.code, FINDING_CODES, `${path}[${index}].code`),
      scope: str(f.scope, `${path}[${index}].scope`),
      classification: oneOf(f.classification, CLASSIFICATIONS, `${path}[${index}].classification`),
      severity: oneOf(f.severity, SEVERITIES, `${path}[${index}].severity`),
      evidence_grade: oneOf(f.evidence_grade, GRADES, `${path}[${index}].evidence_grade`),
      status: oneOf(f.status, FINDING_STATUSES, `${path}[${index}].status`),
      status_reason:
        f.status_reason === null ? null : str(f.status_reason, `${path}[${index}].status_reason`),
      first_seen_sim_ms: integer(f.first_seen_sim_ms, `${path}[${index}].first_seen_sim_ms`),
      detected_sim_ms: integer(f.detected_sim_ms, `${path}[${index}].detected_sim_ms`),
      last_seen_sim_ms: integer(f.last_seen_sim_ms, `${path}[${index}].last_seen_sim_ms`),
      resolved_sim_ms:
        f.resolved_sim_ms === null
          ? null
          : integer(f.resolved_sim_ms, `${path}[${index}].resolved_sim_ms`),
      resolution:
        f.resolution === null
          ? null
          : oneOf(f.resolution, RESOLUTIONS, `${path}[${index}].resolution`),
      sample_refs: list(f.sample_refs, `${path}[${index}].sample_refs`).map((x) =>
        integer(x, `${path}[${index}].sample_refs`),
      ),
      compared_values: rec(
        f.compared_values,
        `${path}[${index}].compared_values`,
      ) as FindingView['compared_values'],
      threshold: str(f.threshold, `${path}[${index}].threshold`),
      suggested_next_check: str(f.suggested_next_check, `${path}[${index}].suggested_next_check`),
      uncertainty: str(f.uncertainty, `${path}[${index}].uncertainty`),
      evidence_history: list(f.evidence_history, `${path}[${index}].evidence_history`).map(
        (e, j) => {
          const ev = rec(e, `${path}[${index}].evidence_history[${j}]`);
          return {
            phase: oneOf(ev.phase, PHASES, `${path}[${index}].evidence_history[${j}].phase`),
            sim_ms: integer(ev.sim_ms, `${path}[${index}].evidence_history[${j}].sim_ms`),
            sample_refs: list(
              ev.sample_refs,
              `${path}[${index}].evidence_history[${j}].sample_refs`,
            ).map((x) => integer(x, `${path}[${index}].evidence_history[${j}].sample_refs`)),
            compared_values: rec(
              ev.compared_values,
              `${path}[${index}].evidence_history[${j}].compared_values`,
            ) as FindingView['compared_values'],
            threshold: str(ev.threshold, `${path}[${index}].evidence_history[${j}].threshold`),
            reason:
              ev.reason === null
                ? null
                : str(ev.reason, `${path}[${index}].evidence_history[${j}].reason`),
          };
        },
      ),
    };
  });
}

/** A complete delivered report, every field checked. */
export function reportOf(sample: LiveSample): DeliveredReport {
  const s = sample as unknown as Record<string, unknown>;
  return {
    source_sequence: integer(s.source_sequence, 'sample.source_sequence'),
    source_sim_ms: integer(s.source_sim_ms, 'sample.source_sim_ms'),
    delivered_sim_ms: integer(s.delivered_sim_ms, 'sample.delivered_sim_ms'),
    heartbeat: bool(s.heartbeat, 'sample.heartbeat'),
    terminal_report: bool(s.terminal_report, 'sample.terminal_report'),
    reported_stage: oneOf(s.reported_stage, STAGES, 'sample.reported_stage'),
    retained_bytes: integer(s.retained_bytes, 'sample.retained_bytes'),
    package_size_bytes: integer(s.package_size_bytes, 'sample.package_size_bytes'),
    displayed_progress_pct: str(s.displayed_progress_pct, 'sample.displayed_progress_pct'),
    throughput_mbps: str(s.throughput_mbps, 'sample.throughput_mbps'),
    connected: bool(s.connected, 'sample.connected'),
    retries: integer(s.retries, 'sample.retries'),
    latency_ms: s.latency_ms === null ? null : integer(s.latency_ms, 'sample.latency_ms'),
    storage_available_bytes: integer(s.storage_available_bytes, 'sample.storage_available_bytes'),
    reported_version: str(s.reported_version, 'sample.reported_version'),
    target_version: str(s.target_version, 'sample.target_version'),
    failure_code: s.failure_code === null ? null : str(s.failure_code, 'sample.failure_code'),
  };
}

export interface LiveVehicleRead {
  vehicle: VehicleAtPosition;
  originSimMs: number | null;
  positionMs: number | null;
  /** The server's estimate, in virtual time; null while it has none. */
  remainingMs: number | null;
}

/** Read one snapshot + the client's samples into the page's vehicle shape. */
export function readLiveVehicle(snapshot: LiveSnapshot, client: LiveClient): LiveVehicleRead {
  const raw = snapshot as unknown as Record<string, unknown>;
  const session = rec(raw.session, 'session');
  const code = str(session.synthetic_code, 'session.synthetic_code');
  const simMs = integer(session.sim_ms, 'session.sim_ms');
  const readings = rec(raw.readings, 'readings');
  const evidence = rec(raw.evidence, 'evidence');
  const origin = maybeNum(evidence.download_started_sim_ms, 'evidence.download_started_sim_ms');
  const policy = rec(raw.policy, 'policy');
  str(policy.version, 'policy.version');
  str(policy.hash, 'policy.hash');
  str(session.engine_version, 'session.engine_version');
  const lastSource = maybeNum(
    evidence.last_report_source_sim_ms,
    'evidence.last_report_source_sim_ms',
  );
  const lastDelivered = maybeNum(
    evidence.last_report_delivered_sim_ms,
    'evidence.last_report_delivered_sim_ms',
  );

  const stage = reading(readings, 'stage');
  const owner = reading(readings, 'owner_display_pct');
  const retained = reading(readings, 'retained_bytes');
  const packageSize = reading(readings, 'package_size_bytes');
  const throughput = reading(readings, 'throughput_mbps');
  const connected = reading(readings, 'connected');
  const retries = reading(readings, 'retries');
  const latency = reading(readings, 'latency_ms');
  const storage = reading(readings, 'storage_available_bytes');
  const reportedVersion = reading(readings, 'reported_version');
  const eta = reading(readings, 'eta_ms');
  const hasReport = lastSource !== null && lastDelivered !== null;
  const lastSample = hasReport
    ? (client.samples.find(
        (sample) =>
          sample.delivered_sim_ms === lastDelivered && sample.source_sim_ms === lastSource,
      ) ?? null)
    : null;
  const known = (r: Reading): unknown => {
    if (r.state === 'CURRENT') return r.value;
    if (r.last !== null) return r.last.value;
    return undefined;
  };
  const packageKnown = known(packageSize);
  const packageBytes: number | null =
    typeof packageKnown === 'number' ? integer(packageKnown, 'readings.package_size_bytes') : null;
  if (hasReport && packageBytes === null) {
    throw new MissingField('The snapshot is missing readings.package_size_bytes.');
  }
  const stageValue = hasReport
    ? oneOf(shown(stage, 'readings.stage'), STAGES, 'readings.stage')
    : null;
  let latestReport: RecordedReport | null = null;
  if (hasReport && lastSource !== null && lastDelivered !== null && stageValue !== null) {
    latestReport = {
      synthetic_code: code,
      source_sequence: lastSample !== null ? lastSample.source_sequence : null,
      source_sim_ms: lastSource,
      delivered_sim_ms: lastDelivered,
      heartbeat: lastSample !== null ? lastSample.heartbeat : null,
      terminal_report:
        stageValue === 'COMPLETED' || stageValue === 'FAILED' || stageValue === 'CANCELLED',
      reported_stage: stageValue,
      retained_bytes: shownInteger(retained, 'readings.retained_bytes'),
      package_size_bytes: packageBytes ?? 0,
      displayed_progress_pct: shownString(owner, 'readings.owner_display_pct'),
      throughput_mbps: shownString(throughput, 'readings.throughput_mbps'),
      connected: shownBool(connected, 'readings.connected'),
      retries: shownInteger(retries, 'readings.retries'),
      // The one value that a report may leave out; then it has no last one either.
      latency_ms:
        latency.state === 'NOT_REPORTED' ? null : shownInteger(latency, 'readings.latency_ms'),
      storage_available_bytes: shownInteger(storage, 'readings.storage_available_bytes'),
      reported_version: shownString(reportedVersion, 'readings.reported_version'),
      target_version: str(session.target_version, 'session.target_version'),
      failure_code:
        lastSample !== null && typeof lastSample.failure_code === 'string'
          ? lastSample.failure_code
          : null,
    } as RecordedReport;
  }

  const reports = client.samples.map((sample) => ({ synthetic_code: code, ...reportOf(sample) }));
  const findings = findingList(raw.findings, 'findings');

  let result: DiagnosticResultView | null = null;
  if (raw.diagnosis !== null && raw.diagnosis !== undefined) {
    const d = rec(raw.diagnosis, 'diagnosis');
    result = {
      sim_ms: integer(raw.evaluated_sim_ms, 'evaluated_sim_ms'),
      summary: oneOf(d.summary, SUMMARY, 'diagnosis.summary'),
      summary_detail: str(d.summary_detail, 'diagnosis.summary_detail'),
      summary_evidence_grade: oneOf(
        d.summary_evidence_grade,
        GRADES,
        'diagnosis.summary_evidence_grade',
      ),
      fresh_valid_samples: null,
      findings,
      assessment: oneOf(d.assessment, ASSESSMENT, 'diagnosis.assessment'),
      checks: checkList(d.checks, 'diagnosis.checks'),
      suspended: list(d.suspended, 'diagnosis.suspended').map((x) => str(x, 'diagnosis.suspended')),
    };
  }

  const outcome = session.observed_outcome;
  const observed: ObservedOutcome | null =
    outcome === 'COMPLETED' ||
    outcome === 'FAILED' ||
    outcome === 'CANCELLED' ||
    outcome === 'UNCONFIRMED'
      ? outcome
      : null;

  const vehicle: VehicleAtPosition = {
    vehicle: {
      synthetic_code: code,
      profile: str(session.vehicle_profile, 'session.vehicle_profile'),
      starting_version: str(session.starting_version, 'session.starting_version'),
      target_version: str(session.target_version, 'session.target_version'),
      package_size_bytes: packageBytes,
    } satisfies VehicleView,
    reports: reports.length > 0 ? reports : latestReport === null ? [] : [latestReport],
    latest_report: latestReport,
    result,
    findings,
    observed_outcome: observed,
    beginning_left_out: client.beginningLeftOut,
    result_missing:
      raw.diagnosis_missing === null || raw.diagnosis_missing === undefined
        ? null
        : oneOf(raw.diagnosis_missing, MISSING, 'diagnosis_missing'),
  };
  return {
    vehicle,
    originSimMs: origin,
    positionMs: origin === null ? null : Math.max(0, simMs - origin),
    remainingMs: eta.state === 'CURRENT' ? integer(eta.value, 'readings.eta_ms.value') : null,
  };
}

const EVIDENCE_STATES = ['CURRENT', 'STALE', 'NONE', 'FINAL', 'ENDED'] as const;

/** A reading as the server gives it: what it does not know stays without a value. */
function detailReading<T>(
  readings: Record<string, unknown>,
  key: keyof VehicleReadings,
  check: (value: unknown, path: string) => T,
): DetailReading<T> {
  const path = `readings.${key}`;
  const { state, value, last, atSimMs } = reading(readings, key);
  if (state === 'NOT_APPLICABLE' || state === 'NOT_REPORTED') return { state };
  if (state === 'CURRENT')
    return { state, value: check(value, path), at_sim_ms: integer(atSimMs, `${path}.at_sim_ms`) };
  return {
    state: 'UNKNOWN',
    last:
      last === null
        ? null
        : {
            value: check(last.value, `${path}.last`),
            at_sim_ms: integer(last.at_sim_ms, `${path}.last.at_sim_ms`),
          },
  };
}

/** What only the page of one vehicle shows, beside the vehicle as in the comparison. */
export function readDetail(snapshot: LiveSnapshot, client: LiveClient): VehicleDetail | null {
  if (client.history === null) return null;
  const raw = snapshot as unknown as Record<string, unknown>;
  const session = rec(raw.session, 'session');
  const readings = rec(raw.readings, 'readings');
  const policy = rec(raw.policy, 'policy');
  const parameters: Record<string, string | number> = {};
  for (const [name, value] of Object.entries(rec(policy.parameters, 'policy.parameters')))
    parameters[name] = typeof value === 'number' ? value : str(value, `policy.parameters.${name}`);
  const requested = session.requested_speed;
  return {
    runner_state: str(session.runner_state, 'session.runner_state'),
    pause_reason:
      session.pause_reason === null ? null : str(session.pause_reason, 'session.pause_reason'),
    requested_speed:
      requested === 'instant' ? requested : integer(requested, 'session.requested_speed'),
    achieved_speed: maybeNum(session.achieved_speed, 'session.achieved_speed'),
    evaluated_sim_ms: integer(raw.evaluated_sim_ms, 'evaluated_sim_ms'),
    readings: {
      stage: detailReading(readings, 'stage', (value, path) => oneOf(value, STAGES, path)),
      owner_display_pct: detailReading(readings, 'owner_display_pct', str),
      received_progress_pct: detailReading(readings, 'received_progress_pct', str),
      retained_bytes: detailReading(readings, 'retained_bytes', integer),
      package_size_bytes: detailReading(readings, 'package_size_bytes', integer),
      throughput_mbps: detailReading(readings, 'throughput_mbps', str),
      connected: detailReading(readings, 'connected', bool),
      retries: detailReading(readings, 'retries', integer),
      latency_ms: detailReading(readings, 'latency_ms', integer),
      storage_available_bytes: detailReading(readings, 'storage_available_bytes', integer),
      reported_version: detailReading(readings, 'reported_version', str),
      eta_ms: detailReading(readings, 'eta_ms', integer),
    },
    evidence_state: oneOf(rec(raw.evidence, 'evidence').state, EVIDENCE_STATES, 'evidence.state'),
    policy: {
      version: str(policy.version, 'policy.version'),
      hash: str(policy.hash, 'policy.hash'),
      parameters,
    },
    history: client.history.view(client.S),
  };
}
