/**
 * Shared vocabulary for the recorded comparison page.
 *
 * The technician-facing names and field spellings mirror the technician views in
 * the database (`vehicles`, `sessions`, `telemetry_samples`, `findings`,
 * `session_events`, `diagnostic_policies`). A `Reading` states whether a value is
 * current or whether the engine says it is no longer current. Nothing in this
 * folder knows about a source, a clock, a component or an engine implementation.
 */

export type SyntheticVehicleCode = string;
export type ObservedOutcome = 'COMPLETED' | 'FAILED' | 'CANCELLED' | 'UNCONFIRMED' | 'PENDING';

export type SummaryCode =
  'CONFIRMED_FAILURE' | 'INSUFFICIENT_EVIDENCE' | 'ABNORMAL_OBSERVATION' | 'NORMAL_OPERATION';

export type AssessmentCode = 'ABNORMAL' | 'NORMAL_SUPPORTED' | 'OBSERVING' | 'UNKNOWN';

export type CheckCode =
  | 'TELEMETRY_STALE'
  | 'EXCESSIVE_RETRIES'
  | 'DOWNLOAD_STALLED'
  | 'NETWORK_THROUGHPUT_LOW'
  | 'PROGRESS_REPORTING_MISMATCH'
  | 'FINAL_REPORT'
  | 'COVERAGE';

export type CheckResult =
  | 'PASSED'
  | 'PENDING'
  | 'FAILED'
  | 'NOT_COMPLETED'
  | 'UNAVAILABLE'
  | 'NOT_APPLICABLE'
  | 'NO_MONITOR';

export type CheckReasonCode =
  | 'CONDITION_FALSE'
  | 'CONDITION_HOLDS'
  | 'FINDING_OPEN'
  | 'WINDOW_FILLING'
  | 'FIRST_REPORT_AFTER_GAP'
  | 'BYTES_FELL'
  | 'NO_TRANSFER'
  | 'INTERVAL_WITHOUT_BYTES'
  | 'RETRIES_PARTLY_UNSEEN'
  | 'NO_REPORT_YET'
  | 'REPORTS_STALE'
  | 'NOT_CONNECTED'
  | 'OTHER_STAGE'
  | 'PACKAGE_COMPLETE'
  | 'RUN_ENDED'
  | 'STAGE_WITHOUT_RULE'
  | 'CONNECTION_LOST_WITHOUT_RULE'
  | 'PACKAGE_COMPLETE_WITHOUT_RULE'
  | 'DISPLAY_AHEAD_WITHOUT_RULE'
  | 'PATTERN_WITHOUT_RULE'
  | 'REPORTED_COMPLETED'
  | 'REPORTED_FAILED'
  | 'REPORTED_CANCELLED';

/** One built-in check of the assessment, as the engine published it. Text is already prose. */
export interface CheckView {
  code: CheckCode;
  result: CheckResult;
  reason_code: CheckReasonCode;
  reason: string;
  window_start_sim_ms: number | null;
  required_ms: number | null;
  occurrence_id: string | null;
}

export type EvidenceGrade = 'STRONG' | 'MODERATE' | 'LIMITED' | 'INSUFFICIENT';
export type FindingClassification =
  'OBSERVED_SYMPTOM' | 'POSSIBLE_CONTRIBUTOR' | 'OBSERVABILITY_GAP';
export type FindingStatus = 'OPEN' | 'SUSPENDED' | 'RESOLVED' | 'ENDED_UNRESOLVED';
export type FindingSeverity = 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW' | 'INFO';
export type Resolution = 'RECOVERED' | 'ENDED_UNRESOLVED';
export type DiagnosticEventType =
  | 'FINDING_OPENED'
  | 'FINDING_SUSPENDED'
  | 'FINDING_RESUMED'
  | 'FINDING_RECOVERED'
  | 'FINDING_ENDED_UNRESOLVED';

export type JsonScalar = string | number | boolean | null;
export type ComparedValues = Record<string, JsonScalar>;

/** A value known at a position, or the engine's statement that it is not known now. */
export interface CurrentReading<T> {
  state: 'current';
  value: T;
  at_sim_ms: number;
}

export interface UnknownReading<T> {
  state: 'unknown';
  last: { value: T; at_sim_ms: number } | null;
}

export type Reading<T> = CurrentReading<T> | UnknownReading<T>;

/** Explicit columns of the technician vehicle projection used by the recording. */
export interface VehicleView {
  synthetic_code: SyntheticVehicleCode;
  profile: string;
  starting_version: string;
  target_version: string;
  package_size_bytes: number | null;
}

/** The delivered-report columns of the technician telemetry view. */
export interface TelemetrySampleView {
  source_sequence: number | null;
  source_sim_ms: number;
  delivered_sim_ms: number;
  heartbeat: boolean | null;
  terminal_report: boolean;
  reported_stage: string;
  retained_bytes: number;
  package_size_bytes: number;
  displayed_progress_pct: string;
  throughput_mbps: string;
  connected: boolean;
  retries: number;
  latency_ms: number | null;
  storage_available_bytes: number;
  reported_version: string;
  target_version: string;
  failure_code: string | null;
}

export interface RecordedReport extends TelemetrySampleView {
  synthetic_code: SyntheticVehicleCode;
}

export interface FindingEvidenceView {
  phase: DiagnosticEventType;
  sim_ms: number;
  sample_refs: readonly number[];
  compared_values: ComparedValues;
  threshold: string;
  reason: string | null;
}

/** One finding at one position: static catalog fields plus the current step's values. */
export interface FindingView {
  occurrence_id: string;
  code: string;
  scope: string;
  classification: FindingClassification;
  severity: FindingSeverity;
  evidence_grade: EvidenceGrade;
  status: FindingStatus;
  status_reason: string | null;
  first_seen_sim_ms: number;
  detected_sim_ms: number;
  last_seen_sim_ms: number;
  resolved_sim_ms: number | null;
  resolution: Resolution | null;
  sample_refs: readonly number[];
  compared_values: ComparedValues;
  threshold: string;
  suggested_next_check: string;
  uncertainty: string;
  evidence_history: readonly FindingEvidenceView[];
}

export interface DiagnosticResultView {
  sim_ms: number;
  summary: SummaryCode;
  summary_detail: string;
  summary_evidence_grade: EvidenceGrade;
  fresh_valid_samples: number | null;
  findings: readonly FindingView[];
  assessment: AssessmentCode;
  checks: readonly CheckView[];
  suspended: readonly string[];
}

/** A technician.session_events projection (diagnostic events only in the recording). */
export interface SessionEventView {
  event_index: number;
  event_type: DiagnosticEventType;
  sim_ms: number;
  code: string;
  occurrence_id: string;
  status_after: FindingStatus;
  evidence: FindingEvidenceView;
}

/** Everything the presentation may use for one vehicle at the current position. */
export interface VehicleAtPosition {
  vehicle: VehicleView;
  reports: readonly RecordedReport[];
  latest_report: RecordedReport | null;
  result: DiagnosticResultView | null;
  findings: readonly FindingView[];
  observed_outcome: ObservedOutcome | null;
  /** True when the page keeps only the newest reports and the beginning is not among them. */
  beginning_left_out?: boolean;
  /** Why there is no present result; only a source that can say it sets this. */
  result_missing?: ResultMissing | null;
}

export type ResultMissing = 'NOT_STARTED' | 'NOT_RECORDED' | 'RUN_ENDED';

/** A technician.diagnostic_policies row, used for provenance in the details. */
export interface DiagnosticPolicyView {
  hash: string;
  version: string;
  canonical_json: string;
}

/** Recording envelope fields shared by both parts. */
export interface RecordingEnvelope {
  format: 'ota-recording/2';
  part: number;
  from_t: number;
  to_t: number;
  step_ms: number;
  t0_sim_ms: number;
  engine_version: string;
  policy_version: string;
  policy_hash: string;
}

export interface RecordingFinding {
  occurrence_id: string;
  synthetic_code: SyntheticVehicleCode;
  code: string;
  scope: string;
  classification: FindingClassification;
  severity: FindingSeverity;
  evidence_grade: EvidenceGrade;
  first_seen_sim_ms: number;
  detected_sim_ms: number;
  threshold: number;
  suggested_next_check: number;
  uncertainty: number;
}

export interface RecordingStepFinding {
  finding: number;
  status: FindingStatus;
  status_reason: number | null;
  last_seen_sim_ms: number;
  resolved_sim_ms: number | null;
  resolution: Resolution | null;
  sample_refs: readonly number[];
  compared_values: ComparedValues;
}

export interface RecordingResult {
  summary: SummaryCode;
  summary_detail: number;
  summary_evidence_grade: EvidenceGrade;
  fresh_valid_samples: number | null;
  findings: readonly RecordingStepFinding[];
  assessment: AssessmentCode;
  checks: readonly RecordingCheck[];
  suspended: readonly string[];
}

/** One engine check in the recording; ``reason`` indexes the shared text table. */
export interface RecordingCheck {
  code: CheckCode;
  result: CheckResult;
  reason_code: CheckReasonCode;
  reason: number;
  window_start_sim_ms: number | null;
  required_ms: number | null;
  occurrence_id: string | null;
}

export interface RecordingStep {
  t: number;
  sim_ms: number;
  results: readonly RecordingResult[];
}

export interface RecordingEvent {
  event_index: number;
  event_type: DiagnosticEventType;
  sim_ms: number;
  code: string;
  occurrence_id: string;
  status_after: FindingStatus;
  evidence: {
    phase: DiagnosticEventType;
    sim_ms: number;
    sample_refs: readonly number[];
    compared_values: ComparedValues;
    threshold: number;
    reason: string | null;
  };
}

export interface RecordingEnd {
  t: number;
  sim_ms: number;
  observed_outcome: Record<SyntheticVehicleCode, ObservedOutcome>;
}

export interface RecordingPart extends RecordingEnvelope {
  vehicles: readonly VehicleView[];
  texts: readonly string[];
  findings: readonly RecordingFinding[];
  reports: readonly RecordedReport[];
  steps: readonly RecordingStep[];
  events: readonly RecordingEvent[];
  end?: RecordingEnd;
}

/** A size that is safe to render in MB without losing the stored byte value. */
export interface ReceivedProgressValue {
  retained_bytes: number;
  package_size_bytes: number;
  progress_pct: number;
}

export interface StageReadingValue {
  reported_stage: string;
  connected: boolean;
  failure_code: string | null;
  reported_version: string;
  terminal_report: boolean;
}

/*
 * One vehicle in detail.  Only a live source has it; the comparison does not need it.
 */

/** A value of the last report with the state that the server gives it. */
export type DetailReading<T> =
  | { state: 'CURRENT'; value: T; at_sim_ms: number }
  | { state: 'UNKNOWN'; last: { value: T; at_sim_ms: number } | null }
  | { state: 'NOT_APPLICABLE' }
  | { state: 'NOT_REPORTED' };

export interface VehicleReadings {
  stage: DetailReading<string>;
  owner_display_pct: DetailReading<string>;
  received_progress_pct: DetailReading<string>;
  retained_bytes: DetailReading<number>;
  package_size_bytes: DetailReading<number>;
  throughput_mbps: DetailReading<string>;
  connected: DetailReading<boolean>;
  retries: DetailReading<number>;
  latency_ms: DetailReading<number>;
  storage_available_bytes: DetailReading<number>;
  reported_version: DetailReading<string>;
  eta_ms: DetailReading<number>;
}

/** A delivered report that has its number. */
export interface DeliveredReport extends TelemetrySampleView {
  source_sequence: number;
}

/** One place on the charts: a delivered report, never a value made from several. */
export interface HistoryPoint extends DeliveredReport {
  /** Reports before this one were made and never delivered, so no line leads here. */
  gap_before: boolean;
  /** Delivered reports directly before this one that the page does not keep. */
  left_out: number;
}

/** The first delivered report that named a stage. */
export interface StageEntry {
  stage: string;
  sim_ms: number;
}

export interface LogLine {
  event_id: number;
  event_type: string;
  sim_ms: number;
  /** The stage reported last at that moment; null before the first report. */
  stage: string | null;
  payload: Readonly<Record<string, unknown>>;
}

/** What the page keeps of the whole run: at most 1,200 points and 500 lines. */
export interface VehicleHistory {
  points: readonly HistoryPoint[];
  /** All delivered reports so far, with those that are not kept. */
  reports: number;
  stages: readonly StageEntry[];
  log: readonly LogLine[];
  /** Lines that are not kept. */
  log_left_out: number;
  /** Complete reports that findings refer to, by their number; never from the points. */
  evidence: ReadonlyMap<number, DeliveredReport>;
  /** Events read so far, and how many there are. */
  read: number;
  events: number;
}

export type EvidenceState = 'CURRENT' | 'STALE' | 'NONE' | 'FINAL' | 'ENDED';

export interface VehicleDetail {
  runner_state: string;
  pause_reason: string | null;
  requested_speed: number | 'instant';
  /** Measured by the server; null while it has none, and always while nothing runs. */
  achieved_speed: number | null;
  /** Virtual time of the answer that everything here belongs to. */
  evaluated_sim_ms: number;
  readings: VehicleReadings;
  evidence_state: EvidenceState;
  policy: { version: string; hash: string; parameters: Readonly<Record<string, string | number>> };
  history: VehicleHistory;
}
