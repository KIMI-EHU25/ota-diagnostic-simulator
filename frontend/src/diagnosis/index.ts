/**
 * Finding code -> title, tint, key evidence and wording, plus the conclusion that
 * follows from the engine's assessment, checks and delivered reports at this
 * position.
 *
 * This module never sees a source, a clock, a vehicle code, a scenario, a seed or
 * the recording. A known code has authored wording; an unseen code falls back to
 * the engine's own threshold text and generic words instead of a guess. The page
 * never turns a threshold or a window into a result of its own: it only reads
 * what the engine calculated.
 */

import type {
  AssessmentCode,
  CheckResult,
  CheckView,
  DiagnosticResultView,
  EvidenceGrade,
  FindingSeverity,
  FindingStatus,
  FindingView,
  ObservedOutcome,
  Reading,
  ReceivedProgressValue,
  ResultMissing,
  StageReadingValue,
  SummaryCode,
  VehicleAtPosition,
} from '@/contracts';
import {
  formatAt,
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
  /** True when current reports are missing; the current readings are then unknown. */
  unknown: boolean;
  conclusion: Conclusion;
  /** Active finding first, otherwise the last finding the engine reported. */
  finding: FindingView | null;
  findings: readonly FindingView[];
  openFindings: readonly FindingView[];
  suspendedFindings: readonly FindingView[];
  checks: readonly CheckView[];
  assessment: AssessmentCode | null;
  ownerDisplay: Reading<number>;
  receivedProgress: Reading<ReceivedProgressValue>;
  throughput: Reading<number>;
  lastStage: Reading<StageReadingValue>;
  ageMs: number | null;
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
export function movingNote(stage: string | null): string {
  if (stage !== null && AFTER_DOWNLOAD.has(stage)) return 'Download finished';
  return 'No time estimate';
}

/** Every open finding names its next check; a suspended earlier finding keeps its own. */
export function nextCheckText(assessment: Assessment): string {
  if (assessment.openFindings.length > 0) {
    return joinUnique(assessment.openFindings.map((finding) => finding.suggested_next_check));
  }
  if (assessment.suspendedFindings.length > 0) {
    return joinUnique(assessment.suspendedFindings.map((finding) => finding.suggested_next_check));
  }
  const finding = assessment.finding;
  if (finding?.resolution === 'RECOVERED') {
    return assessment.conclusion.kind === 'ok'
      ? 'Nothing for this update. The finding recovered before the end.'
      : 'The finding recovered. No further check is suggested for it.';
  }
  if (assessment.assessment === 'ABNORMAL' && finding) return finding.suggested_next_check;
  if (assessment.conclusion.kind === 'ok') return 'Nothing for this update.';
  if (assessment.conclusion.kind === 'none' && finding) return finding.suggested_next_check;
  return 'No check suggested.';
}

function joinUnique(values: readonly string[]): string {
  return [...new Set(values.filter((value) => value.length > 0))].join(' ');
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
  VERIFICATION_FAILED: 'Verification failed',
};

const KEY_BY_CODE: Record<string, KeyRow> = {
  DOWNLOAD_STALLED: 'moving',
  PROGRESS_REPORTING_MISMATCH: 'received',
  TELEMETRY_STALE: 'age',
  NETWORK_THROUGHPUT_LOW: 'moving',
  EXCESSIVE_RETRIES: 'last',
  VERIFICATION_FAILED: 'last',
};

const KIND_BY_CODE: Record<string, ConclusionKind> = {
  DOWNLOAD_STALLED: 'high',
  PROGRESS_REPORTING_MISMATCH: 'med',
  TELEMETRY_STALE: 'unk',
  NETWORK_THROUGHPUT_LOW: 'med',
  EXCESSIVE_RETRIES: 'med',
  VERIFICATION_FAILED: 'high',
};

const STATUS_WORDS: Record<FindingStatus, string> = {
  OPEN: 'open',
  SUSPENDED: 'suspended',
  RESOLVED: 'recovered',
  ENDED_UNRESOLVED: 'ended without recovery',
};

const CHECK_RESULT_WORDS: Record<CheckResult, string> = {
  PASSED: 'Passed',
  PENDING: 'Pending',
  FAILED: 'Failed',
  NOT_COMPLETED: 'Not completed',
  UNAVAILABLE: 'Unavailable',
  NOT_APPLICABLE: 'Not applicable',
  NO_MONITOR: 'No monitor',
};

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

/** The two times a finding carries, in the engine's virtual time. */
export function findingTimes(finding: FindingView, t0SimMs: number): string {
  return `since ${formatAt(finding.first_seen_sim_ms, t0SimMs)}, confirmed at ${formatAt(
    finding.detected_sim_ms,
    t0SimMs,
  )}`;
}

function findingDetailLine(finding: FindingView, t0SimMs: number): string {
  return `${capitalize(finding.severity.toLowerCase())} severity, ${findingTimes(finding, t0SimMs)}`;
}

function findingStatusLine(finding: FindingView): string {
  return `${titleForFinding(finding)}: ${STATUS_WORDS[finding.status]}`;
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
    case 'VERIFICATION_FAILED':
      return 'The vehicle reported that the package check failed.';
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
      const unchanged = numeric(values.unchanged_elapsed_ms);
      const observed =
        unchanged === null
          ? 'No new data has been reported.'
          : `No new data has been reported for ${formatSecondsValue(unchanged)}.`;
      const shown =
        displayed === null
          ? 'The displayed progress matches the last report.'
          : `The ${formatPercent(displayed)} you see matches the last report.`;
      return `${observed} We cannot see whether the download stopped or the car is busy with something else. ${shown}`;
    }
    case 'PROGRESS_REPORTING_MISMATCH': {
      const displayed = numeric(values.displayed_progress_pct);
      return `The download is still running. ${displayed === null ? 'The displayed progress is' : `The ${formatPercent(displayed)} you see is`} out of date.`;
    }
    case 'TELEMETRY_STALE':
      return 'We cannot see the car’s current state. The update may be running, stopped or finished.';
    case 'VERIFICATION_FAILED':
      return 'The update did not finish. The vehicle reported that the package check failed. Please keep this report.';
    default:
      return null;
  }
}

function tellForFindings(findings: readonly FindingView[]): string | null {
  const tells = findings.map(findingOwnerWording).filter((tell): tell is string => tell !== null);
  return tells.length > 0 ? tells.join(' ') : null;
}

/** A card for one or more open findings: every finding is named and keeps both times. */
function findingsConclusion(findings: readonly FindingView[], t0SimMs: number): Conclusion {
  const primary = findings[0];
  const title = findings.map(titleForFinding).join(' and ');
  const text = findings.map(findingStatement).join(' ');
  const detail = findings
    .map((finding) =>
      findings.length === 1
        ? findingDetailLine(finding, t0SimMs)
        : `${titleForFinding(finding)}: ${findingDetailLine(finding, t0SimMs)}.`,
    )
    .join(' ');
  return {
    kind: kindForFinding(primary),
    title,
    text,
    detail,
    key: keyRowForFinding(primary),
    tell: tellForFindings(findings),
    finding: primary,
  };
}

/** Rounded down to 0.001 as the server does it: 100 % only when every byte is there. */
function receivedPercent(retained: number, size: number): number {
  return Math.floor((retained * 100_000) / size) / 1000;
}

function terminalReading<T>(value: T, atSimMs: number, unknownNow: boolean): Reading<T> {
  if (unknownNow) return { state: 'unknown', last: { value, at_sim_ms: atSimMs } };
  return { state: 'current', value, at_sim_ms: atSimMs };
}

/** The observed time only, from the engine's window and the evaluation time of the result. */
export function checkObservedText(check: CheckView, resultSimMs: number): string | null {
  if (check.window_start_sim_ms === null || check.required_ms === null) return null;
  const observed = Math.max(0, resultSimMs - check.window_start_sim_ms);
  return `${trimDecimal(observed / 1000, 1)} of ${formatSecondsValue(check.required_ms)} observed`;
}

export function checkResultWord(result: CheckResult): string {
  return CHECK_RESULT_WORDS[result];
}

export function checkTitle(check: CheckView): string {
  return humanizeIdentifier(check.code);
}

/** Why there is no result for the present. */
const NO_RESULT: Record<ResultMissing, string> = {
  NOT_STARTED: 'The simulation has not been started.',
  NOT_RECORDED: 'No report has been received yet.',
  RUN_ENDED: 'The simulation ended and no final report was received.',
};

/** The reason the engine gave for an UNKNOWN assessment; the page invents no rule. */
function unknownReason(
  checks: readonly CheckView[],
  result: DiagnosticResultView | null,
  suspendedFindings: readonly FindingView[],
  missing: ResultMissing | null | undefined,
): string {
  if (!result) return NO_RESULT[missing ?? 'NOT_RECORDED'];
  const telemetry = checks.find((check) => check.code === 'TELEMETRY_STALE');
  if (telemetry && (telemetry.result === 'FAILED' || telemetry.result === 'UNAVAILABLE')) {
    return telemetry.reason;
  }
  const unavailable = checks.find((check) => check.result === 'UNAVAILABLE');
  if (unavailable) return unavailable.reason;
  const coverage = checks.find(
    (check) => check.code === 'COVERAGE' && check.result === 'NO_MONITOR',
  );
  if (coverage) return coverage.reason;
  if (suspendedFindings.length > 0) {
    return 'A final report was received while an earlier finding was not confirmed.';
  }
  return result.summary_detail || 'Current reports do not cover this state.';
}

/** "Still checking: ..." names pending checks with their observed window; no forecast. */
function stillCheckingItems(
  checks: readonly CheckView[],
  resultSimMs: number,
  suspendedFindings: readonly FindingView[],
): string[] {
  const awaiting = checks.filter(
    (check) => check.result === 'PENDING' || check.result === 'NOT_COMPLETED',
  );
  if (awaiting.length > 0) {
    return awaiting.map((check) => {
      const observed = checkObservedText(check, resultSimMs);
      return observed === null
        ? `${checkTitle(check)}: ${check.reason}`
        : `${checkTitle(check)}: ${observed}`;
    });
  }
  return suspendedFindings.map(
    (finding) => `${titleForFinding(finding)}: not confirmed at present`,
  );
}

function conclusionFromAssessment(
  vehicle: VehicleAtPosition,
  t0SimMs: number,
  assessment: AssessmentCode | null,
  openFindings: readonly FindingView[],
  suspendedFindings: readonly FindingView[],
  checks: readonly CheckView[],
  result: DiagnosticResultView | null,
): Conclusion {
  const lastFinding =
    vehicle.findings.length > 0 ? vehicle.findings[vehicle.findings.length - 1] : null;
  const finding = openFindings[0] ?? lastFinding;
  const resultSimMs = result?.sim_ms ?? 0;

  if (assessment === 'ABNORMAL') {
    if (openFindings.length > 0) return findingsConclusion(openFindings, t0SimMs);
    return {
      kind: 'med',
      title: 'Abnormal observation',
      text: result?.summary_detail || 'The engine reports an abnormal observation.',
      detail: '',
      key: null,
      tell: tellForFindings(openFindings),
      finding,
    };
  }

  if (assessment === 'NORMAL_SUPPORTED') {
    return {
      kind: 'ok',
      title: 'Progress confirmed by current evidence',
      text: result?.summary_detail || 'Fresh reports, and every applicable check has passed.',
      detail: '',
      key: null,
      tell: null,
      finding: lastFinding,
    };
  }

  if (assessment === 'OBSERVING') {
    const items = stillCheckingItems(checks, resultSimMs, suspendedFindings);
    return {
      kind: 'none',
      title:
        items.length > 0
          ? `No abnormality confirmed. Still checking: ${items.join(' ')}`
          : 'No abnormality confirmed. Still checking.',
      text:
        items.length > 0
          ? 'The present checks have not yet confirmed or cleared an abnormality.'
          : 'The engine is still observing; no finding is open.',
      detail: '',
      key: null,
      tell: null,
      finding,
    };
  }

  return {
    kind: 'unk',
    title: 'Present state unknown',
    text: unknownReason(checks, result, suspendedFindings, vehicle.result_missing),
    detail: openFindings.map((openFinding) => findingDetailLine(openFinding, t0SimMs)).join(' '),
    key: openFindings[0] ? keyRowForFinding(openFindings[0]) : null,
    tell: tellForFindings(openFindings),
    finding,
  };
}

function conclusionFromOutcome(
  outcome: ObservedOutcome,
  vehicle: VehicleAtPosition,
  t0SimMs: number,
  assessment: AssessmentCode | null,
  openFindings: readonly FindingView[],
  suspendedFindings: readonly FindingView[],
  checks: readonly CheckView[],
): Conclusion | null {
  const report = vehicle.latest_report;
  if (!report) return null;
  const reportedAt = formatAt(report.source_sim_ms, t0SimMs);
  const lastFinding =
    vehicle.findings.length > 0 ? vehicle.findings[vehicle.findings.length - 1] : null;
  const finding = openFindings[0] ?? lastFinding;

  if (outcome === 'UNCONFIRMED') {
    return {
      kind: 'unk',
      title: 'The simulation ended. No final report was received.',
      text: 'The run ended without a confirming report. This is neither success nor failure.',
      detail: finding ? findingStatusLine(finding) : 'No confirming report was received.',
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

  if (outcome === 'FAILED') {
    if (openFindings.length > 0) {
      const card = findingsConclusion(openFindings, t0SimMs);
      return {
        ...card,
        text: `Vehicle reported ${report.failure_code ?? 'FAILED'} at ${reportedAt}. ${card.text}`,
        tell:
          card.tell ??
          `The update did not finish. Your car still reports version ${report.reported_version}.`,
      };
    }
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
    // A final report that arrives while a finding is SUSPENDED leaves the assessment
    // UNKNOWN; the earlier finding stays visible beside that uncertain present.
    if (assessment === 'UNKNOWN') {
      return {
        kind: 'unk',
        title: 'Present state unknown',
        text: unknownReason(checks, vehicle.result, suspendedFindings, vehicle.result_missing),
        detail: `Completed, confirmed: vehicle reported version ${report.reported_version} at ${reportedAt}.`,
        key: null,
        tell: null,
        finding,
      };
    }
    if (openFindings.length > 0) {
      const card = findingsConclusion(openFindings, t0SimMs);
      return {
        ...card,
        text: `The update is complete. Vehicle reported version ${report.reported_version} at ${reportedAt}. ${card.text}`,
      };
    }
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

  return null;
}

/** The single place a position's conclusion is derived from the engine's result. */
export function assessVehicle(
  vehicle: VehicleAtPosition,
  positionSimMs: number,
  t0SimMs: number,
): Assessment {
  const report = vehicle.latest_report;
  const findings = vehicle.findings;
  const result = vehicle.result;
  const checks = result?.checks ?? [];
  const assessment = result?.assessment ?? null;
  const openFindings = findings.filter((finding) => finding.status === 'OPEN');
  const suspendedIds = new Set(result?.suspended ?? []);
  const suspendedFindings = findings.filter((finding) => suspendedIds.has(finding.occurrence_id));
  const lastFinding = findings.length > 0 ? findings[findings.length - 1] : null;
  const telemetryCheck = checks.find((check) => check.code === 'TELEMETRY_STALE');
  const staleByCheck = telemetryCheck
    ? telemetryCheck.result === 'FAILED' || telemetryCheck.result === 'UNAVAILABLE'
    : findings.some((finding) => finding.code === 'TELEMETRY_STALE' && finding.status === 'OPEN') ||
      result?.summary === 'INSUFFICIENT_EVIDENCE';
  // After the end without a final report the last values are history, however fresh they were.
  const over = vehicle.result_missing === 'RUN_ENDED';
  const unknown = Boolean(report) && (Boolean(staleByCheck) || over);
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
              ? receivedPercent(report.retained_bytes, report.package_size_bytes)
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

  const ageSimMs = report ? (result?.sim_ms ?? positionSimMs) : positionSimMs;
  const ageMs = report === null ? null : Math.max(0, ageSimMs - report.source_sim_ms);

  const outcome = vehicle.observed_outcome;
  const outcomeConclusion = outcome
    ? conclusionFromOutcome(
        outcome,
        vehicle,
        t0SimMs,
        assessment,
        openFindings,
        suspendedFindings,
        checks,
      )
    : null;
  const conclusion =
    outcomeConclusion ??
    conclusionFromAssessment(
      vehicle,
      t0SimMs,
      assessment,
      openFindings,
      suspendedFindings,
      checks,
      result,
    );

  return {
    hasReport: report !== null,
    unknown,
    conclusion,
    finding: openFindings[0] ?? lastFinding,
    findings,
    openFindings,
    suspendedFindings,
    checks,
    assessment,
    ownerDisplay,
    receivedProgress,
    throughput,
    lastStage,
    ageMs,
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
