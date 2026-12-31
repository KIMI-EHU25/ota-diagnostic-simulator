/**
 * Words for the page of one vehicle.  They name what the server delivered; no number of a rule
 * stands here, and nothing is concluded.
 */

import type {
  AssessmentCode,
  FindingSeverity,
  FindingView,
  LogLine,
  VehicleDetail,
} from '@/contracts';
import { formatStage, humanizeIdentifier, trimDecimal } from '@/format';
import { findingCodeTitle } from '.';

export const ASSESSMENT_WORDS: Record<AssessmentCode, string> = {
  NORMAL_SUPPORTED: 'Normal Supported',
  ABNORMAL: 'Abnormal',
  OBSERVING: 'Observing',
  UNKNOWN: 'Unknown',
};

const PAUSE_WORDS: Record<string, string> = {
  OPERATOR: 'Paused.',
  BARRIER: 'Paused at the common stop of the comparison.',
  BACKEND_RESTART: 'Paused by a restart of the backend.',
  DATABASE_LOST: 'Paused because the database could not be reached.',
  SESSION_ERROR: 'Paused because of an error in the simulation.',
  STATE_UNREADABLE: 'Paused because the stored state could not be read.',
};

/** What the simulation does, and its speed only while it runs. */
export function runWords(detail: VehicleDetail): string {
  switch (detail.runner_state) {
    case 'CREATED':
      return 'The simulation has not been started.';
    case 'FINISHED':
      return 'The simulation has ended.';
    case 'CANCELLED':
      return 'The simulation was cancelled.';
    case 'RUNNING': {
      const asked =
        detail.requested_speed === 'instant' ? 'as fast as possible' : `${detail.requested_speed}x`;
      const speed = detail.achieved_speed;
      return speed === null
        ? `Running. Requested ${asked}, the speed is not measured yet.`
        : `Running. Requested ${asked}, running at ${trimDecimal(speed, speed < 10 ? 1 : 0)}x.`;
    }
    default:
      return PAUSE_WORDS[detail.pause_reason ?? ''] ?? 'Paused.';
  }
}

/** Settings of the policy in words, in the order of the page.  Their numbers come from it. */
const SETTINGS: readonly (readonly [
  group: string,
  rows: readonly (readonly [string, string])[],
])[] = [
  [
    'Reports',
    [
      ['expected_heartbeat_ms', 'A report is expected every'],
      ['telemetry_stale_after_heartbeats', 'Reports count as missing after'],
      ['telemetry_recovery_samples', 'Reports count as back after'],
    ],
  ],
  ['Download stalled', [['download_stalled_after_ms', 'No new bytes, with reports arriving, for']]],
  [
    'Slow download',
    [
      ['throughput_low_window_ms', 'The mean rate is taken over'],
      ['throughput_low_lt_mbps', 'It is low when it is'],
      ['throughput_low_sustained_ms', 'A finding opens when it stays low for'],
      ['throughput_recovery_gte_mbps', 'It has recovered when it is'],
      ['throughput_recovery_sustained_ms', 'and stays there for'],
    ],
  ],
  [
    'Display behind the download',
    [
      ['progress_mismatch_gt_pp', 'Received and displayed progress differ by'],
      ['progress_mismatch_sustained_ms', 'A finding opens when that lasts for'],
      ['progress_mismatch_clear_lte_pp', 'They agree again when they differ by'],
      ['progress_mismatch_clear_sustained_ms', 'and stay there for'],
    ],
  ],
  [
    'Too many retries',
    [
      ['excessive_retries_window_ms', 'Retries are counted over the last'],
      ['excessive_retries_gt', 'A finding opens at'],
      ['excessive_retries_clear_quiet_ms', 'It ends after a time without retries of'],
    ],
  ],
  [
    'All findings',
    [
      [
        'finding_cooldown_ms',
        'After a recovery the same finding opens again at the earliest after',
      ],
      ['evidence_sample_limit', 'Reports named as evidence of a finding, at most'],
    ],
  ],
];
const IDENTITY = new Set(['policy_id', 'profile', 'version', 'schema_version']);

const OPERATORS: readonly (readonly [RegExp, string])[] = [
  [/_gte(_|$)/, 'at least '],
  [/_lte(_|$)/, 'at most '],
  [/_gt(_|$)/, 'more than '],
  [/_lt(_|$)/, 'less than '],
];

/** The unit and the operator are part of the name of a setting. */
export function settingValue(name: string, value: string | number): string {
  const operator = OPERATORS.find(([pattern]) => pattern.test(name))?.[1] ?? '';
  const number = Number(value);
  if (name.endsWith('_ms')) return `${operator}${trimDecimal(number / 1000)} s`;
  if (name.endsWith('_mbps')) return `${operator}${value} Mbps`;
  if (name.endsWith('_pp')) return `${operator}${value} percentage points`;
  if (name.endsWith('_heartbeats')) return `${operator}${value} expected reports that did not come`;
  if (name.endsWith('_samples')) return `${operator}${value} fresh reports in a row`;
  if (name.includes('retries')) return `${operator}${value} retries`;
  return `${operator}${value}`;
}

export interface PolicyGroup {
  title: string;
  rows: { name: string; label: string; value: string }[];
}

/** Every setting of the policy.  One without words of its own is shown with its name. */
export function policyGroups(parameters: Readonly<Record<string, string | number>>): PolicyGroup[] {
  const known = new Set(SETTINGS.flatMap(([, rows]) => rows.map(([name]) => name)));
  const row = (name: string, label: string) => ({
    name,
    label,
    value: settingValue(name, parameters[name]),
  });
  const groups = SETTINGS.map(([title, rows]) => ({
    title,
    rows: rows.filter(([name]) => name in parameters).map(([name, label]) => row(name, label)),
  }));
  const others = Object.keys(parameters)
    .filter((name) => !known.has(name) && !IDENTITY.has(name))
    .map((name) => row(name, humanizeIdentifier(name)));
  return [...groups, { title: 'Other settings', rows: others }].filter(
    (group) => group.rows.length > 0,
  );
}

const EVENT_WORDS: Record<string, string> = {
  SESSION_CREATED: 'Session created',
  SESSION_STARTED: 'Simulation started',
  SESSION_PAUSED: 'Simulation paused',
  SESSION_RESUMED: 'Simulation resumed',
  SPEED_CHANGED: 'Speed changed',
  RESTART_PAUSED: 'Paused by a restart',
  SESSION_FINISHED: 'Simulation ended',
  SESSION_CANCELLED: 'Simulation cancelled',
  RESOURCE_LIMIT: 'Limit reached',
  TELEMETRY_RECEIVED: 'Report received',
  FINDING_OPENED: 'Finding opened',
  FINDING_SUSPENDED: 'Finding suspended',
  FINDING_RESUMED: 'Finding resumed',
  FINDING_RECOVERED: 'Finding recovered',
  FINDING_ENDED_UNRESOLVED: 'Finding ended without recovery',
  ASSESSMENT_CHANGED: 'Assessment changed',
};

export function eventWords(type: string): string {
  return EVENT_WORDS[type] ?? humanizeIdentifier(type);
}

const text = (value: unknown): string => (typeof value === 'string' ? value : '');

/** The rest of a line in the log, from the payload of its event. */
export function logDetail(line: LogLine): string {
  const { payload } = line;
  switch (line.event_type) {
    case 'TELEMETRY_RECEIVED': {
      const stage = formatStage(text(payload.reported_stage));
      return payload.terminal_report === true ? `${stage}, final report` : stage;
    }
    case 'SPEED_CHANGED':
      return `from ${String(payload.old_speed)} to ${String(payload.new_speed)}`;
    case 'SESSION_STARTED':
      return `speed ${String(payload.speed)}`;
    case 'SESSION_PAUSED':
    case 'RESTART_PAUSED':
      return humanizeIdentifier(text(payload.reason));
    case 'SESSION_FINISHED':
      return humanizeIdentifier(text(payload.observed_outcome));
    case 'RESOURCE_LIMIT':
      return humanizeIdentifier(text(payload.resource));
    case 'ASSESSMENT_CHANGED':
      return ASSESSMENT_WORDS[payload.assessment as AssessmentCode] ?? '';
    default:
      return payload.code === undefined ? '' : findingCodeTitle(text(payload.code));
  }
}

/** Only a finding has a severity; the server gives it. */
export function logSeverity(
  line: LogLine,
  findings: readonly FindingView[],
): FindingSeverity | null {
  const id = line.payload.occurrence_id;
  return findings.find((finding) => finding.occurrence_id === id)?.severity ?? null;
}
