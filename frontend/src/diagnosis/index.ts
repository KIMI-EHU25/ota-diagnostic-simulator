/**
 * Finding code -> title, tint, key evidence and wording, plus the conclusion that
 * follows from the engine's result and delivered reports at this position.
 *
 * This module never sees a source, a clock, a vehicle code, a scenario, a seed or
 * the recording. A known code has authored wording; an unseen code falls back to
 * the engine's own threshold text and generic words instead of a guess.
 */

import type {
  EvidenceGrade,
  FindingSeverity,
  FindingStatus,
  FindingView,
  ObservedOutcome,
  Reading,
  ReceivedProgressValue,
  StageReadingValue,
  SummaryCode,
  VehicleAtPosition,
} from '@/contracts';
import {
  formatAt,
  formatEta,
  formatPercent,
  formatSecondsValue,
  humanizeIdentifier,
  numeric,
  tOf,
  trimDecimal,
} from '@/format';

export type ConclusionKind = 'high' | 'med' | 'unk' | 'ok' | 'failed' | 'none';
export type KeyRow = 'owner' | 'received' | 'moving' | 'age' | 'last';

export interface Conclusion {
  kind: ConclusionKind;
  title: string;
  text: string;
  detail: string;
  key: KeyRow | null;
  tell: string | null;
  finding: FindingView | null;
}

export interface Assessment {
  hasReport: boolean;
  unknown: boolean;
  conclusion: Conclusion;
  /** Active finding first, otherwise the last finding the engine reported. */
  finding: FindingView | null;
  findings: readonly FindingView[];
  ownerDisplay: Reading<number>;
  receivedProgress: Reading<ReceivedProgressValue>;
  throughput: Reading<number>;
  lastStage: Reading<StageReadingValue>;
  ageMs: number | null;
  etaMs: number | null;
  terminal: boolean;
}

export const NO_CAUSE_NOTE =
  'No cause is established: a finding describes an observed symptom or a gap in observation, not a proven cause.';

const AFTER_DOWNLOAD = new Set([
  'VERIFYING',
  'READY_TO_INSTALL',
  'INSTALLING',
  'POST_INSTALL_CHECK',
  'COMPLETED',
]);

/** A note for the throughput row; "Download finished" only after the download stage. */
export function movingNote(assessment: Assessment, stage: string | null): string {
  if (assessment.etaMs !== null) return formatEta(assessment.etaMs);
  if (stage !== null && AFTER_DOWNLOAD.has(stage)) return 'Download finished';
  return 'No time estimate';
}

/** Recovery may be mentioned only for a finding whose resolution is RECOVERED. */
export function nextCheckText(assessment: Assessment): string {
  const finding = assessment.conclusion.finding;
  if (assessment.conclusion.kind === 'ok') {
    return finding?.resolution === 'RECOVERED'
      ? 'Nothing for this update. The finding recovered before the end.'
      : 'Nothing for this update.';
  }
  if (assessment.conclusion.kind === 'none' && finding?.resolution === 'RECOVERED') {
    return 'The finding recovered. No further check is suggested for it.';
  }
  if (finding) return finding.suggested_next_check;
  return 'No check suggested.';
}

/** Rules-row label: the page never uses the phrase "Normal operation". */
export function summaryLabel(summary: SummaryCode): string {
  if (summary === 'NORMAL_OPERATION') return 'No abnormality confirmed';
  return humanizeIdentifier(summary);
}

const TITLES: Record<string, string> = {
  DOWNLOAD_STALLED: 'Download stalled',
  PROGRESS_REPORTING_MISMATCH: 'Display behind the download',
  TELEMETRY_STALE: 'No current reports',
  NETWORK_THROUGHPUT_LOW: 'Slow download',
  EXCESSIVE_RETRIES: 'Too many retries',
};

const KEY_BY_CODE: Record<string, KeyRow> = {
  DOWNLOAD_STALLED: 'moving',
  PROGRESS_REPORTING_MISMATCH: 'received',
  TELEMETRY_STALE: 'age',
  NETWORK_THROUGHPUT_LOW: 'moving',
  EXCESSIVE_RETRIES: 'last',
};

const KIND_BY_CODE: Record<string, ConclusionKind> = {
  DOWNLOAD_STALLED: 'high',
  PROGRESS_REPORTING_MISMATCH: 'med',
  TELEMETRY_STALE: 'unk',
  NETWORK_THROUGHPUT_LOW: 'med',
  EXCESSIVE_RETRIES: 'med',
};

const STATUS_WORDS: Record<FindingStatus, string> = {
  OPEN: 'open',
  SUSPENDED: 'suspended',
  RESOLVED: 'recovered',
  ENDED_UNRESOLVED: 'ended without recovery',
};

function isActive(finding: FindingView): boolean {
  return finding.status === 'OPEN' || finding.status === 'SUSPENDED';
}

function capitalize(value: string): string {
  return value.length === 0 ? value : value[0].toUpperCase() + value.slice(1);
}

function humanizeCode(code: string): string {
  return capitalize(code.toLowerCase().replace(/_/g, ' '));
}

export function titleForFinding(finding: FindingView): string {
  return TITLES[finding.code] ?? humanizeCode(finding.code);
}

export function keyRowForFinding(finding: FindingView): KeyRow | null {
  return KEY_BY_CODE[finding.code] ?? null;
}

function kindForFinding(finding: FindingView): ConclusionKind {
  const authored = KIND_BY_CODE[finding.code];
  if (authored) return authored;
  if (finding.classification === 'OBSERVABILITY_GAP') return 'unk';
  if (finding.severity === 'CRITICAL' || finding.severity === 'HIGH') return 'high';
  if (finding.severity === 'MEDIUM' || finding.severity === 'LOW') return 'med';
  return 'none';
}

function severityLine(finding: FindingView, t0SimMs: number): string {
  const severity = capitalize(finding.severity.toLowerCase());
  return `${severity} severity, since ${formatAt(finding.first_seen_sim_ms, t0SimMs)}`;
}

function findingStatusLine(finding: FindingView): string {
  return `${titleForFinding(finding)}: ${STATUS_WORDS[finding.status]}`;
}

function timeOrNow(value: number | null, fallback: number): number {
  return value ?? fallback;
}

function findingStatement(finding: FindingView): string {
  const values = finding.compared_values;
  switch (finding.code) {
    case 'DOWNLOAD_STALLED': {
      const unchanged = numeric(values.unchanged_elapsed_ms);
      return unchanged === null
        ? 'No new bytes are being retained, while reports keep arriving.'
        : `No new bytes for ${formatSecondsValue(unchanged)}, while reports keep arriving.`;
    }
    case 'PROGRESS_REPORTING_MISMATCH': {
      const received = values.retained_progress_pct;
      const displayed = values.displayed_progress_pct;
      const receivedText =
        typeof received === 'string' || typeof received === 'number'
          ? formatPercent(received)
          : 'More data';
      const displayedText =
        typeof displayed === 'string' || typeof displayed === 'number'
          ? formatPercent(displayed)
          : 'the display';
      return `${receivedText} received, ${displayedText} displayed, still downloading.`;
    }
    case 'TELEMETRY_STALE': {
      const age = numeric(values.age_ms);
      return age === null
        ? 'The last report is old. Present state unknown.'
        : `Last report ${formatSecondsValue(age)} old. Present state unknown.`;
    }
    default:
      return finding.threshold
        ? `Rule met: ${finding.threshold}.`
        : humanizeCode(finding.code) + '.';
  }
}

function findingOwnerWording(finding: FindingView): string | null {
  const values = finding.compared_values;
  switch (finding.code) {
    case 'DOWNLOAD_STALLED': {
      const displayed = numeric(values.displayed_progress_pct);
      return `The download has stopped. ${displayed === null ? 'The displayed progress is' : `The ${formatPercent(displayed)} you see is`} correct.`;
    }
    case 'PROGRESS_REPORTING_MISMATCH': {
      const displayed = numeric(values.displayed_progress_pct);
      return `The download is still running. ${displayed === null ? 'The displayed progress is' : `The ${formatPercent(displayed)} you see is`} out of date.`;
    }
    case 'TELEMETRY_STALE':
      return 'We cannot see the car’s current state. The update may be running, stopped or finished.';
    default:
      return null;
  }
}

function activeConclusion(finding: FindingView, t0SimMs: number): Conclusion {
  return {
    kind: kindForFinding(finding),
    title: titleForFinding(finding),
    text: findingStatement(finding),
    detail: severityLine(finding, t0SimMs),
    key: keyRowForFinding(finding),
    tell: findingOwnerWording(finding),
    finding,
  };
}

function terminalReading<T>(value: T, atSimMs: number, unknownNow: boolean): Reading<T> {
  if (unknownNow) return { state: 'unknown', last: { value, at_sim_ms: atSimMs } };
  return { state: 'current', value, at_sim_ms: atSimMs };
}

function conclusionFromOutcome(
  outcome: ObservedOutcome,
  vehicle: VehicleAtPosition,
  t0SimMs: number,
  finding: FindingView | null,
): Conclusion | null {
  const report = vehicle.latest_report;
  if (!report) return null;
  const reportedAt = formatAt(report.source_sim_ms, t0SimMs);
  if (outcome === 'FAILED') {
    return {
      kind: 'failed',
      title: 'Failed, confirmed',
      text: `Vehicle reported ${report.failure_code ?? 'FAILED'} at ${reportedAt}.`,
      detail: finding ? findingStatusLine(finding) : 'The update did not finish.',
      key: 'last',
      tell: `The update did not finish. Your car still reports version ${report.reported_version}.`,
      finding,
    };
  }
  if (outcome === 'COMPLETED') {
    return {
      kind: 'ok',
      title: 'Completed, confirmed',
      text: `Vehicle reported version ${report.reported_version} at ${reportedAt}.`,
      detail: finding ? findingStatusLine(finding) : 'The update finished.',
      key: 'last',
      tell: `The update is complete. Your car reports version ${report.reported_version}.`,
      finding,
    };
  }
  if (outcome === 'UNCONFIRMED') {
    return {
      kind: 'unk',
      title: 'Unconfirmed',
      text: 'The run ended without a confirming report. This is neither success nor failure.',
      detail: finding ? severityLine(finding, t0SimMs) : 'No confirming report was received.',
      key: 'age',
      tell: 'We have no confirmation that the update finished. Please check the version on the car’s screen.',
      finding,
    };
  }
  if (outcome === 'CANCELLED') {
    return {
      kind: 'none',
      title: 'Run cancelled',
      text: 'An operator cancelled the run. This is not a vehicle failure.',
      detail: finding ? findingStatusLine(finding) : '',
      key: null,
      tell: null,
      finding,
    };
  }
  return null;
}

function conclusionWithoutOutcome(
  vehicle: VehicleAtPosition,
  t0SimMs: number,
  active: FindingView | null,
  lastFinding: FindingView | null,
): Conclusion {
  if (active) return activeConclusion(active, t0SimMs);
  if (!vehicle.latest_report) {
    return {
      kind: 'none',
      title: 'No report yet',
      text: 'No report has been received yet.',
      detail: '',
      key: null,
      tell: null,
      finding: null,
    };
  }
  const summary = vehicle.result?.summary ?? null;
  if (summary === 'NORMAL_OPERATION') {
    const closed = lastFinding;
    const recoveredText =
      closed && closed.resolution === 'RECOVERED'
        ? `${titleForFinding(closed)}: recovered at ${formatAt(
            timeOrNow(closed.resolved_sim_ms, closed.last_seen_sim_ms),
            t0SimMs,
          )}.`
        : 'Fresh reports, and no rule is met.';
    return {
      kind: 'none',
      title: 'No abnormality confirmed',
      text: recoveredText,
      detail: closed ? '' : 'Fresh reports, and no rule is met.',
      key: null,
      tell: null,
      finding: closed,
    };
  }
  if (summary === 'INSUFFICIENT_EVIDENCE') {
    return {
      kind: 'unk',
      title: 'Not enough evidence yet',
      text: vehicle.result?.summary_detail || 'Two fresh reports are needed before a statement.',
      detail: '',
      key: null,
      tell: null,
      finding: lastFinding,
    };
  }
  if (summary === 'ABNORMAL_OBSERVATION') {
    return {
      kind: 'med',
      title: 'Abnormal observation',
      text: vehicle.result?.summary_detail || 'The engine reports an abnormal observation.',
      detail: '',
      key: null,
      tell: null,
      finding: lastFinding,
    };
  }
  return {
    kind: 'unk',
    title: 'Not enough evidence yet',
    text: 'Two fresh reports are needed before a statement.',
    detail: '',
    key: null,
    tell: null,
    finding: lastFinding,
  };
}

/** The single place a position's conclusion is derived from the engine's result. */
export function assessVehicle(
  vehicle: VehicleAtPosition,
  positionSimMs: number,
  t0SimMs: number,
): Assessment {
  const report = vehicle.latest_report;
  const findings = vehicle.findings;
  const openFindings = findings.filter((finding) => finding.status === 'OPEN');
  // An OPEN finding is present-tense evidence. A SUSPENDED finding may be shown as
  // an earlier finding but never supplies the current conclusion. When telemetry
  // is stale the engine's OPEN TELEMETRY_STALE is the conclusion to use.
  const active =
    openFindings.find((finding) => finding.code === 'TELEMETRY_STALE') ?? openFindings[0] ?? null;
  const lastFinding = findings.length > 0 ? findings[findings.length - 1] : null;
  const allActive = findings.filter(isActive);
  const stale = allActive.some((finding) => finding.code === 'TELEMETRY_STALE');
  const unknown = Boolean(report) && (stale || vehicle.result?.summary === 'INSUFFICIENT_EVIDENCE');
  const terminal = report?.terminal_report ?? false;

  const ownerDisplay: Reading<number> = report
    ? terminalReading(Number(report.displayed_progress_pct), report.source_sim_ms, unknown)
    : { state: 'unknown', last: null };

  const receivedProgress: Reading<ReceivedProgressValue> = report
    ? terminalReading(
        {
          retained_bytes: report.retained_bytes,
          package_size_bytes: report.package_size_bytes,
          progress_pct:
            report.package_size_bytes > 0
              ? (report.retained_bytes * 100) / report.package_size_bytes
              : 0,
        },
        report.source_sim_ms,
        unknown,
      )
    : { state: 'unknown', last: null };

  const throughputValue = report ? Number(report.throughput_mbps) : null;
  const throughput: Reading<number> =
    report && throughputValue !== null
      ? terminalReading(throughputValue, report.source_sim_ms, unknown)
      : { state: 'unknown', last: null };

  const stageValue: StageReadingValue | null = report
    ? {
        reported_stage: report.reported_stage,
        connected: report.connected,
        failure_code: report.failure_code,
        reported_version: report.reported_version,
        terminal_report: report.terminal_report,
      }
    : null;
  const lastStage: Reading<StageReadingValue> =
    report && stageValue
      ? terminalReading(stageValue, report.source_sim_ms, unknown)
      : { state: 'unknown', last: null };

  const ageSimMs = vehicle.result?.sim_ms ?? positionSimMs;
  const ageMs = report === null ? null : Math.max(0, ageSimMs - report.source_sim_ms);
  const etaMs =
    report &&
    !unknown &&
    !terminal &&
    report.reported_stage === 'DOWNLOADING' &&
    throughputValue !== null &&
    throughputValue > 0
      ? (((report.package_size_bytes - report.retained_bytes) * 8) /
          (throughputValue * 1_000_000)) *
        1000
      : null;

  const outcome = vehicle.observed_outcome;
  const outcomeConclusion = outcome
    ? conclusionFromOutcome(outcome, vehicle, t0SimMs, active ?? lastFinding)
    : null;
  const conclusion =
    outcomeConclusion ?? conclusionWithoutOutcome(vehicle, t0SimMs, active, lastFinding);

  return {
    hasReport: report !== null,
    unknown,
    conclusion,
    finding: active ?? lastFinding,
    findings,
    ownerDisplay,
    receivedProgress,
    throughput,
    lastStage,
    ageMs,
    etaMs,
    terminal,
  };
}

/** Used by the summary heading; a card must never decide its own diagnosis. */
export function assessmentOutcomeLabel(assessment: Assessment): string {
  return assessment.conclusion.title;
}

export function severityWords(severity: FindingSeverity): string {
  return capitalize(severity.toLowerCase());
}

export function evidenceGradeWords(grade: EvidenceGrade): string {
  return grade === 'INSUFFICIENT' ? 'insufficient evidence' : capitalize(grade.toLowerCase());
}

export { tOf, trimDecimal };

/** Exposed for tests and for formatting a threshold without reading a source. */
export function findingCodeTitle(code: string): string {
  return TITLES[code] ?? humanizeCode(code);
}

export type { FindingSeverity };
