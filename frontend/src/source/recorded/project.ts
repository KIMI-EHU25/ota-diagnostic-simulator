/**
 * Pure release projection: turn recording parts plus a position into exactly the
 * data a page may know at that position. Nothing after the position is included.
 */

import type {
  DiagnosticResultView,
  FindingEvidenceView,
  FindingView,
  ObservedOutcome,
  RecordingEvent,
  RecordingFinding,
  RecordingPart,
  RecordingResult,
  RecordingStepFinding,
  TelemetrySampleView,
  VehicleAtPosition,
  VehicleView,
  RecordedReport,
} from '@/contracts';
import { stepIndexAt } from '@/playback';

interface JoinedFindingBase extends Omit<
  RecordingFinding,
  'threshold' | 'suggested_next_check' | 'uncertainty'
> {
  threshold: string;
  suggested_next_check: string;
  uncertainty: string;
}

function textAt(texts: readonly string[], index: number): string {
  const value = texts[index];
  return typeof value === 'string' ? value : '';
}

function joinFindings(
  part1: RecordingPart,
  part2: RecordingPart | null,
  texts: readonly string[],
): JoinedFindingBase[] {
  const findings = part2 ? [...part1.findings, ...part2.findings] : [...part1.findings];
  return findings.map((finding) => ({
    ...finding,
    threshold: textAt(texts, finding.threshold),
    suggested_next_check: textAt(texts, finding.suggested_next_check),
    uncertainty: textAt(texts, finding.uncertainty),
  }));
}

function evidenceFromEvent(event: RecordingEvent, texts: readonly string[]): FindingEvidenceView {
  return {
    phase: event.evidence.phase,
    sim_ms: event.evidence.sim_ms,
    sample_refs: event.evidence.sample_refs,
    compared_values: event.evidence.compared_values,
    threshold: textAt(texts, event.evidence.threshold),
    reason: event.evidence.reason,
  };
}

function outcomeFromStage(stage: string): ObservedOutcome | null {
  if (stage === 'COMPLETED' || stage === 'FAILED' || stage === 'CANCELLED') return stage;
  return null;
}

function joinResult(
  result: RecordingResult,
  catalog: readonly JoinedFindingBase[],
  events: readonly RecordingEvent[],
  simMs: number,
  texts: readonly string[],
): DiagnosticResultView {
  const findings: FindingView[] = result.findings.flatMap((stepFinding: RecordingStepFinding) => {
    const base = catalog[stepFinding.finding];
    if (!base) return [];
    const evidence_history = events
      .filter(
        (event) => event.occurrence_id === base.occurrence_id && event.evidence.sim_ms <= simMs,
      )
      .map((event) => evidenceFromEvent(event, texts));
    return [
      {
        occurrence_id: base.occurrence_id,
        code: base.code,
        scope: base.scope,
        classification: base.classification,
        severity: base.severity,
        evidence_grade: base.evidence_grade,
        status: stepFinding.status,
        status_reason:
          stepFinding.status_reason === null ? null : textAt(texts, stepFinding.status_reason),
        first_seen_sim_ms: base.first_seen_sim_ms,
        detected_sim_ms: base.detected_sim_ms,
        last_seen_sim_ms: stepFinding.last_seen_sim_ms,
        resolved_sim_ms: stepFinding.resolved_sim_ms,
        resolution: stepFinding.resolution,
        sample_refs: stepFinding.sample_refs,
        compared_values: stepFinding.compared_values,
        threshold: base.threshold,
        suggested_next_check: base.suggested_next_check,
        uncertainty: base.uncertainty,
        evidence_history,
      },
    ];
  });
  return {
    sim_ms: simMs,
    summary: result.summary,
    summary_detail: textAt(texts, result.summary_detail),
    summary_evidence_grade: result.summary_evidence_grade,
    fresh_valid_samples: result.fresh_valid_samples,
    findings,
    assessment: result.assessment,
    checks: result.checks.map((check) => ({ ...check, reason: textAt(texts, check.reason) })),
    suspended: result.suspended,
  };
}

export interface Projection {
  vehicles: VehicleAtPosition[];
  axisMaxMs: number;
  ended: boolean;
  endPositionMs: number | null;
}

export function projectRecording(
  part1: RecordingPart,
  part2: RecordingPart | undefined,
  positionMs: number,
): Projection {
  const barrierMs = part1.to_t * 1000;
  // Past the split the second part becomes part of the projected world; at or
  // before the barrier it is invisible even if it happens to be cached.
  const later = part2 && positionMs > barrierMs ? part2 : null;
  const end = later?.end ?? null;
  const endPositionMs = end ? end.t * 1000 : null;
  const maxPosition = endPositionMs ?? barrierMs;
  const at = Math.min(maxPosition, Math.max(0, positionMs));
  const simMs = part1.t0_sim_ms + at;

  const texts = later ? [...part1.texts, ...later.texts] : [...part1.texts];
  const catalog = joinFindings(part1, later, texts);
  const reports: RecordedReport[] = later
    ? [...part1.reports, ...later.reports]
    : [...part1.reports];
  const steps = later ? [...part1.steps, ...later.steps] : [...part1.steps];
  const events = later ? [...part1.events, ...later.events] : [...part1.events];
  const stepIndex = stepIndexAt(steps, at);
  const step = stepIndex >= 0 ? steps[stepIndex] : null;

  const vehicles: VehicleAtPosition[] = part1.vehicles.map(
    (vehicle: VehicleView, index: number) => {
      const code = vehicle.synthetic_code;
      const delivered = reports.filter(
        (report) => report.synthetic_code === code && report.delivered_sim_ms <= simMs,
      );
      const latest = delivered.length > 0 ? delivered[delivered.length - 1] : null;
      const stepResult = step?.results[index];
      const result = stepResult
        ? joinResult(stepResult, catalog, events, step.sim_ms, texts)
        : null;

      let observed_outcome: ObservedOutcome | null = null;
      if (end && at >= endPositionMs!) {
        observed_outcome = end.observed_outcome[code] ?? null;
      } else if (latest?.terminal_report) {
        observed_outcome = outcomeFromStage(latest.reported_stage);
      }

      return {
        vehicle,
        reports: delivered,
        latest_report: latest,
        result,
        findings: result?.findings ?? [],
        observed_outcome,
      };
    },
  );

  return {
    vehicles,
    axisMaxMs: endPositionMs ?? barrierMs,
    ended: end !== null && at >= endPositionMs!,
    endPositionMs,
  };
}

/** Type-only helper to keep the report projection and the technician view aligned. */
export type RecordedTelemetry = TelemetrySampleView;
