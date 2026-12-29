/**
 * Read the live technician snapshot into the vehicle shape the page shows.
 *
 * Nothing here decides a diagnosis: summary, assessment, checks and findings are the
 * server's values.  A field that a card needs is checked; when it is absent the reader
 * stops with an error naming the field instead of filling in a value.
 */

import type {
  CheckView,
  DiagnosticResultView,
  EvidenceGrade,
  FindingView,
  ObservedOutcome,
  RecordedReport,
  VehicleAtPosition,
  VehicleView,
} from '@/contracts';
import type { LiveClient } from './client';
import type { LiveSample, LiveSnapshot } from './types';

export class MissingField extends Error {}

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
  const state = str(raw.state, `readings.${key}.state`);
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
      code: str(c.code, `${path}[${index}].code`) as CheckView['code'],
      result: str(c.result, `${path}[${index}].result`) as CheckView['result'],
      reason_code: str(c.reason_code, `${path}[${index}].reason_code`) as CheckView['reason_code'],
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
      code: str(f.code, `${path}[${index}].code`),
      scope: str(f.scope, `${path}[${index}].scope`),
      classification: str(
        f.classification,
        `${path}[${index}].classification`,
      ) as FindingView['classification'],
      severity: str(f.severity, `${path}[${index}].severity`) as FindingView['severity'],
      evidence_grade: str(f.evidence_grade, `${path}[${index}].evidence_grade`) as EvidenceGrade,
      status: str(f.status, `${path}[${index}].status`) as FindingView['status'],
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
          : (str(f.resolution, `${path}[${index}].resolution`) as FindingView['resolution']),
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
            phase: str(
              ev.phase,
              `${path}[${index}].evidence_history[${j}].phase`,
            ) as FindingView['evidence_history'][number]['phase'],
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

function sampleReport(sample: LiveSample, code: string): RecordedReport {
  const s = sample as unknown as Record<string, unknown>;
  return {
    synthetic_code: code,
    source_sequence: integer(s.source_sequence, 'sample.source_sequence'),
    source_sim_ms: integer(s.source_sim_ms, 'sample.source_sim_ms'),
    delivered_sim_ms: integer(s.delivered_sim_ms, 'sample.delivered_sim_ms'),
    heartbeat: bool(s.heartbeat, 'sample.heartbeat'),
    terminal_report: bool(s.terminal_report, 'sample.terminal_report'),
    reported_stage: str(s.reported_stage, 'sample.reported_stage'),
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
  originSimMs: number;
  positionMs: number;
}

/** Read one snapshot + the client's samples into the page's vehicle shape. */
export function readLiveVehicle(snapshot: LiveSnapshot, client: LiveClient): LiveVehicleRead {
  const raw = snapshot as unknown as Record<string, unknown>;
  const session = rec(raw.session, 'session');
  const code = str(session.synthetic_code, 'session.synthetic_code');
  const simMs = integer(session.sim_ms, 'session.sim_ms');
  const readings = rec(raw.readings, 'readings');
  const evidence = rec(raw.evidence, 'evidence');
  const origin =
    maybeNum(evidence.download_started_sim_ms, 'evidence.download_started_sim_ms') ?? 0;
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
  const lastSample = client.samples[client.samples.length - 1] ?? null;

  const packageBytes = shownInteger(packageSize, 'readings.package_size_bytes');
  const stageValue = shownString(stage, 'readings.stage');
  const latestReport: RecordedReport | null =
    lastSource === null || lastDelivered === null
      ? null
      : {
          synthetic_code: code,
          source_sequence: lastSample?.source_sequence ?? 0,
          source_sim_ms: lastSource,
          delivered_sim_ms: lastDelivered,
          heartbeat: lastSample !== null && lastSample.heartbeat === true,
          terminal_report:
            stageValue === 'COMPLETED' || stageValue === 'FAILED' || stageValue === 'CANCELLED',
          reported_stage: stageValue,
          retained_bytes: shownInteger(retained, 'readings.retained_bytes'),
          package_size_bytes: packageBytes,
          displayed_progress_pct: shownString(owner, 'readings.owner_display_pct'),
          throughput_mbps: shownString(throughput, 'readings.throughput_mbps'),
          connected: shownBool(connected, 'readings.connected'),
          retries: shownInteger(retries, 'readings.retries'),
          latency_ms: (() => {
            const v = shown(latency, 'readings.latency_ms');
            return v === null ? null : integer(v, 'readings.latency_ms');
          })(),
          storage_available_bytes: shownInteger(storage, 'readings.storage_available_bytes'),
          reported_version: shownString(reportedVersion, 'readings.reported_version'),
          target_version: str(session.target_version, 'session.target_version'),
          failure_code:
            lastSample !== null && typeof lastSample.failure_code === 'string'
              ? lastSample.failure_code
              : null,
        };

  const reports = client.samples.map((sample) => sampleReport(sample, code));
  const findings = findingList(raw.findings, 'findings');

  let result: DiagnosticResultView | null = null;
  if (raw.diagnosis !== null && raw.diagnosis !== undefined) {
    const d = rec(raw.diagnosis, 'diagnosis');
    result = {
      sim_ms: integer(raw.evaluated_sim_ms, 'evaluated_sim_ms'),
      summary: str(d.summary, 'diagnosis.summary') as DiagnosticResultView['summary'],
      summary_detail: str(d.summary_detail, 'diagnosis.summary_detail'),
      summary_evidence_grade: str(
        d.summary_evidence_grade,
        'diagnosis.summary_evidence_grade',
      ) as EvidenceGrade,
      fresh_valid_samples: client.samples.length,
      findings,
      assessment: str(d.assessment, 'diagnosis.assessment') as DiagnosticResultView['assessment'],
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
  };
  return { vehicle, originSimMs: origin, positionMs: Math.max(0, simMs - origin) };
}
