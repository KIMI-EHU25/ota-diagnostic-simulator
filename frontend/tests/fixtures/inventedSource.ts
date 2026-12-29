/**
 * A second, entirely invented source for the proof-of-reuse test.
 *
 * It has other vehicle codes, releases one report per play call, has no seek,
 * no speed choices and no restart, and can be interrupted and recovered. It
 * implements the same ComparisonSource interface; no component is changed.
 */

import type {
  AssessmentCode,
  CheckView,
  FindingView,
  RecordedReport,
  VehicleAtPosition,
  VehicleView,
} from '@/contracts';
import type { ComparisonSource, SourceState } from '@/source';
import { RECORDED_WORDS } from '@/source/words';

const CODES = ['INV-A1', 'INV-B2', 'INV-C3'] as const;
const THRESHOLD = 'made-up threshold: value > 5';

const VEHICLES: VehicleView[] = CODES.map((synthetic_code) => ({
  synthetic_code,
  profile: 'invented-profile',
  starting_version: 'v0',
  target_version: 'v1',
  package_size_bytes: 1_000_000_000,
}));

function report(
  code: string,
  sequence: number,
  simMs: number,
  retained: number,
  displayed: string,
  throughput: string,
  stage = 'DOWNLOADING',
): RecordedReport {
  return {
    synthetic_code: code,
    source_sequence: sequence,
    source_sim_ms: simMs,
    delivered_sim_ms: simMs,
    heartbeat: true,
    terminal_report: false,
    reported_stage: stage,
    retained_bytes: retained,
    package_size_bytes: 1_000_000_000,
    displayed_progress_pct: displayed,
    throughput_mbps: throughput,
    connected: true,
    retries: 0,
    latency_ms: null,
    storage_available_bytes: 5_000_000_000,
    reported_version: 'v0',
    target_version: 'v1',
    failure_code: null,
  };
}

function inventedFinding(simMs: number): FindingView {
  return {
    occurrence_id: 'invented-occurrence',
    code: 'INVENTED_OBSERVATION',
    scope: 'session',
    classification: 'OBSERVED_SYMPTOM',
    severity: 'MEDIUM',
    evidence_grade: 'LIMITED',
    status: 'OPEN',
    status_reason: null,
    first_seen_sim_ms: simMs,
    detected_sim_ms: simMs,
    last_seen_sim_ms: simMs,
    resolved_sim_ms: null,
    resolution: null,
    sample_refs: [1],
    compared_values: { made_up_value: 7 },
    threshold: THRESHOLD,
    suggested_next_check: 'Look at the made-up value on the next report.',
    uncertainty: 'This invented finding proves only that wording comes from data.',
    evidence_history: [
      {
        phase: 'FINDING_OPENED',
        sim_ms: simMs,
        sample_refs: [1],
        compared_values: { made_up_value: 7 },
        threshold: THRESHOLD,
        reason: null,
      },
    ],
  };
}

function inventedChecks(active: boolean): CheckView[] {
  return [
    {
      code: 'TELEMETRY_STALE',
      result: 'PASSED',
      reason_code: 'CONDITION_FALSE',
      reason: 'The invented source delivers reports.',
      window_start_sim_ms: null,
      required_ms: null,
      occurrence_id: null,
    },
    {
      code: 'EXCESSIVE_RETRIES',
      result: active ? 'FAILED' : 'PASSED',
      reason_code: active ? 'FINDING_OPEN' : 'CONDITION_FALSE',
      reason: active
        ? 'The invented check found a made-up rule.'
        : 'The invented retry count is low.',
      window_start_sim_ms: null,
      required_ms: null,
      occurrence_id: active ? 'invented-occurrence' : null,
    },
    {
      code: 'DOWNLOAD_STALLED',
      result: 'PASSED',
      reason_code: 'CONDITION_FALSE',
      reason: 'The invented download moves.',
      window_start_sim_ms: null,
      required_ms: null,
      occurrence_id: null,
    },
    {
      code: 'NETWORK_THROUGHPUT_LOW',
      result: 'PASSED',
      reason_code: 'CONDITION_FALSE',
      reason: 'The invented rate is fast enough.',
      window_start_sim_ms: null,
      required_ms: null,
      occurrence_id: null,
    },
    {
      code: 'PROGRESS_REPORTING_MISMATCH',
      result: 'PASSED',
      reason_code: 'CONDITION_FALSE',
      reason: 'The invented display matches the invented bytes.',
      window_start_sim_ms: null,
      required_ms: null,
      occurrence_id: null,
    },
  ];
}

interface Frame {
  vehicle: number;
  retained: number;
  displayed: string;
  throughput: string;
  stage?: string;
  finding?: boolean;
}

const FRAMES: Frame[] = [
  { vehicle: 0, retained: 100_000_000, displayed: '10.000', throughput: '2.000' },
  { vehicle: 1, retained: 200_000_000, displayed: '20.000', throughput: '3.000' },
  { vehicle: 2, retained: 300_000_000, displayed: '30.000', throughput: '4.000' },
  { vehicle: 0, retained: 400_000_000, displayed: '40.000', throughput: '2.000', finding: true },
  { vehicle: 1, retained: 500_000_000, displayed: '50.000', throughput: '3.000' },
  { vehicle: 2, retained: 600_000_000, displayed: '60.000', throughput: '4.000' },
];

export interface InventedSource extends ComparisonSource {
  /** Test-only hooks; the page never calls these. */
  interrupt(): void;
  reportCount(): number;
}

export function createInventedSource(): InventedSource {
  let frameIndex = 0;
  let status: SourceState['status'] = 'ready';
  let error: string | null = null;
  let ended = false;
  let findingSince: number | null = null;
  const reports: RecordedReport[][] = CODES.map(() => []);

  function build(): SourceState {
    const positionMs = frameIndex * 5_000;
    const vehicles: VehicleAtPosition[] = CODES.map((_code, index) => {
      const vehicleReports = reports[index];
      const latest = vehicleReports.length > 0 ? vehicleReports[vehicleReports.length - 1] : null;
      const activeFinding = index === 0 && findingSince !== null;
      const findings = activeFinding ? [inventedFinding(findingSince ?? 0)] : [];
      const assessment: AssessmentCode = activeFinding ? 'ABNORMAL' : 'NORMAL_SUPPORTED';
      const result = latest
        ? {
            sim_ms: positionMs,
            summary: activeFinding
              ? ('ABNORMAL_OBSERVATION' as const)
              : ('NORMAL_OPERATION' as const),
            summary_detail: activeFinding
              ? 'Made-up observation is active.'
              : 'Fresh invented reports.',
            summary_evidence_grade: 'LIMITED' as const,
            fresh_valid_samples: vehicleReports.length,
            findings,
            assessment,
            checks: inventedChecks(activeFinding),
            suspended: [] as string[],
          }
        : null;
      return {
        vehicle: VEHICLES[index],
        reports: vehicleReports,
        latest_report: latest,
        result,
        findings,
        observed_outcome: null,
      };
    });

    return {
      status,
      error,
      positionMs,
      vehiclePositionMs: Object.fromEntries(
        vehicles.map((vehicle) => [vehicle.vehicle.synthetic_code, positionMs]),
      ),
      link: 'none',
      timeOriginSimMs: 0,
      paused: true,
      ended,
      speed: 1,
      axisMaxMs: Math.max(60_000, positionMs),
      vehicles,
      capabilities: {
        seek: false,
        speeds: [],
        restart: false,
        checkpoints: [],
      },
      provenance: null,
      words: RECORDED_WORDS,
    };
  }

  let state = build();
  const listeners = new Set<() => void>();
  const emit = () => {
    state = build();
    for (const listener of [...listeners]) listener();
  };

  function play(): void {
    if (status !== 'ready' || ended) return;
    const frame = FRAMES[frameIndex];
    if (!frame) {
      ended = true;
      emit();
      return;
    }
    const simMs = (frameIndex + 1) * 5_000;
    reports[frame.vehicle].push(
      report(
        CODES[frame.vehicle],
        reports[frame.vehicle].length + 1,
        simMs,
        frame.retained,
        frame.displayed,
        frame.throughput,
        frame.stage ?? 'DOWNLOADING',
      ),
    );
    frameIndex += 1;
    if (frameIndex === 4) findingSince = frameIndex * 5_000;
    if (frameIndex === FRAMES.length) ended = true;
    emit();
  }

  return {
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    getState: () => state,
    play,
    pause: () => undefined,
    seek: () => undefined,
    seekToEnd: () => undefined,
    setSpeed: () => undefined,
    restart: () => undefined,
    retry: () => {
      if (status !== 'error') return;
      status = 'ready';
      error = null;
      emit();
    },
    dispose: () => listeners.clear(),
    interrupt: () => {
      status = 'error';
      error = 'The invented feed was interrupted.';
      emit();
    },
    reportCount: () => reports.reduce((total, entries) => total + entries.length, 0),
  };
}
