import { describe, expect, it } from 'vitest';
import rawPart1 from '../public/recording/part-1.json';
import rawPart2 from '../public/recording/part-2.json';
import type { FindingView, RecordingPart, VehicleAtPosition } from '@/contracts';
import {
  assessVehicle,
  checkObservedText,
  checkResultWord,
  findingCodeTitle,
  keyRowForFinding,
  movingNote,
  titleForFinding,
} from '@/diagnosis';
import { projectRecording } from '@/source/recorded';

const part1 = rawPart1 as unknown as RecordingPart;
const part2 = rawPart2 as unknown as RecordingPart;
const T0 = part1.t0_sim_ms;

function atBarrier() {
  const projection = projectRecording(part1, undefined, 600_000);
  return Object.fromEntries(
    projection.vehicles.map((vehicle) => [
      vehicle.findings[0].code,
      { vehicle, assessment: assessVehicle(vehicle, T0 + 600_000, T0) },
    ]),
  );
}

describe('diagnosis follows the engine result and finding code', () => {
  it('at 600 s gives three different conclusions with code-selected key evidence', () => {
    const byCode = atBarrier();
    expect(byCode.DOWNLOAD_STALLED.assessment.conclusion.title).toBe('Download stalled');
    expect(byCode.DOWNLOAD_STALLED.assessment.conclusion.key).toBe('moving');
    expect(byCode.PROGRESS_REPORTING_MISMATCH.assessment.conclusion.title).toBe(
      'Display behind the download',
    );
    expect(byCode.PROGRESS_REPORTING_MISMATCH.assessment.conclusion.key).toBe('received');
    expect(byCode.TELEMETRY_STALE.assessment.conclusion.title).toBe('Present state unknown');
    expect(byCode.TELEMETRY_STALE.assessment.conclusion.key).toBe('age');
  });

  it('marks only stale telemetry as unknown and keeps a real 0 Mbps current', () => {
    const byCode = atBarrier();
    const stall = byCode.DOWNLOAD_STALLED.assessment;
    const mismatch = byCode.PROGRESS_REPORTING_MISMATCH.assessment;
    const stale = byCode.TELEMETRY_STALE.assessment;

    expect(stall.unknown).toBe(false);
    expect(stall.throughput).toEqual({ state: 'current', value: 0, at_sim_ms: T0 + 600_000 });
    expect(stall.ownerDisplay.state).toBe('current');
    expect(mismatch.unknown).toBe(false);
    expect(mismatch.receivedProgress.state).toBe('current');
    expect(
      mismatch.receivedProgress.state === 'current' && mismatch.receivedProgress.value.progress_pct,
    ).toBe(75);
    expect(mismatch.assessment).toBe('ABNORMAL');
    expect(mismatch.checks.map((check) => check.code)).toEqual([
      'TELEMETRY_STALE',
      'EXCESSIVE_RETRIES',
      'DOWNLOAD_STALLED',
      'NETWORK_THROUGHPUT_LOW',
      'PROGRESS_REPORTING_MISMATCH',
    ]);
    expect(
      mismatch.checks.find((check) => check.code === 'PROGRESS_REPORTING_MISMATCH')?.result,
    ).toBe('FAILED');

    expect(stale.unknown).toBe(true);
    expect(stale.assessment).toBe('UNKNOWN');
    expect(stale.conclusion.title).toBe('Present state unknown');
    expect(stale.conclusion.text).toContain('No current reports');
    for (const reading of [
      stale.ownerDisplay,
      stale.receivedProgress,
      stale.throughput,
      stale.lastStage,
    ]) {
      expect(reading.state).toBe('unknown');
    }
    expect(stale.ageMs).toBe(200_000);
    expect(stale.checks.map((check) => check.result)).toEqual([
      'FAILED',
      'UNAVAILABLE',
      'UNAVAILABLE',
      'UNAVAILABLE',
      'UNAVAILABLE',
    ]);
    expect(checkResultWord(stale.checks[0].result)).toBe('Failed');
    expect(checkResultWord('NOT_APPLICABLE')).toBe('Not applicable');
    expect(checkResultWord('UNAVAILABLE')).toBe('Unavailable');
    if (stale.throughput.state === 'unknown') {
      expect(stale.throughput.last?.value).toBe(10);
      expect(stale.throughput.last?.at_sim_ms).toBe(T0 + 400_000);
    } else {
      throw new Error('stale throughput must not be current');
    }
  });

  it('at 400 s every vehicle is confirmed by current evidence and has no open finding', () => {
    const projection = projectRecording(part1, undefined, 400_000);
    const assessments = projection.vehicles.map((vehicle) =>
      assessVehicle(vehicle, T0 + 400_000, T0),
    );
    for (const assessment of assessments) {
      expect(assessment.assessment).toBe('NORMAL_SUPPORTED');
      expect(assessment.conclusion.title).toBe('Progress confirmed by current evidence');
      expect(assessment.conclusion.text).toBe(
        'Fresh evidence is sufficient and no supported abnormal observation is active.',
      );
      expect(assessment.conclusion.key).toBeNull();
      expect(assessment.unknown).toBe(false);
      expect(assessment.finding).toBeNull();
      expect(assessment.openFindings).toEqual([]);
      expect(assessment.suspendedFindings).toEqual([]);
      expect(assessment.checks.every((check) => check.result === 'PASSED')).toBe(true);
      expect(assessment.ageMs).toBe(0);
    }
    expect(
      new Set(
        assessments.map(
          (entry) => entry.ownerDisplay.state === 'current' && entry.ownerDisplay.value,
        ),
      ),
    ).toEqual(new Set([50]));
  });

  it('at the end the observed outcome takes precedence and unconfirmed data stay unknown', () => {
    const end = projectRecording(part1, part2, 1_055_000);
    const assessments = new Map(
      end.vehicles.map((vehicle) => [
        vehicle.observed_outcome,
        assessVehicle(vehicle, T0 + 1_055_000, T0),
      ]),
    );
    expect(assessments.get('COMPLETED')?.conclusion.title).toBe('Completed, confirmed');
    expect(assessments.get('FAILED')?.conclusion.title).toBe('Failed, confirmed');
    expect(assessments.get('UNCONFIRMED')?.conclusion.title).toBe(
      'The simulation ended. No final report was received.',
    );
    expect(assessments.get('COMPLETED')?.assessment).toBe('NORMAL_SUPPORTED');
    expect(assessments.get('FAILED')?.assessment).toBe('ABNORMAL');
    expect(assessments.get('UNCONFIRMED')?.assessment).toBe('UNKNOWN');
    expect(assessments.get('FAILED')?.conclusion.key).toBe('last');
    expect(assessments.get('COMPLETED')?.conclusion.key).toBe('last');
    expect(assessments.get('UNCONFIRMED')?.conclusion.key).toBe('age');
    expect(assessments.get('UNCONFIRMED')?.unknown).toBe(true);
    expect(assessments.get('UNCONFIRMED')?.ageMs).toBe(655_000);
    expect(assessments.get('FAILED')?.conclusion.text).toBe(
      'Vehicle reported TRANSFER_TIMEOUT at t = 700 s.',
    );
    expect(assessments.get('COMPLETED')?.conclusion.text).toBe(
      'Vehicle reported version SYN-1.5.0 at t = 1055 s.',
    );
    expect(assessments.get('UNCONFIRMED')?.conclusion.text).toContain(
      'neither success nor failure',
    );
    expect(assessments.get('UNCONFIRMED')?.conclusion.text).not.toContain('vehicle');
  });

  it('at the start shows the observed window and names every pending check', () => {
    const projection = projectRecording(part1, undefined, 0);
    const assessment = assessVehicle(projection.vehicles[0], T0, T0);
    expect(assessment.assessment).toBe('OBSERVING');
    expect(assessment.conclusion.title).toContain('No abnormality confirmed. Still checking:');
    expect(assessment.conclusion.title).toContain('0 of 30 s observed');
    const throughput = assessment.checks.find((check) => check.code === 'NETWORK_THROUGHPUT_LOW')!;
    expect(throughput.result).toBe('NOT_COMPLETED');
    expect(checkObservedText(throughput, T0)).toBe('0 of 30 s observed');
    expect(throughput.window_start_sim_ms).toBe(T0);
    expect(throughput.required_ms).toBe(30_000);
  });

  it('shows both times of a finding and the engine reason for an uncertain present', () => {
    const barrier = atBarrier();
    expect(barrier.DOWNLOAD_STALLED.assessment.conclusion.detail).toBe(
      'High severity, since t = 400 s, confirmed at t = 520 s',
    );
    expect(barrier.PROGRESS_REPORTING_MISMATCH.assessment.conclusion.detail).toBe(
      'Medium severity, since t = 485 s, confirmed at t = 515 s',
    );
    expect(barrier.TELEMETRY_STALE.assessment.conclusion.text).toBe(
      'No current reports: the report age is at or above the telemetry stale limit.',
    );
  });

  it('changes no conclusion when only the vehicle code changes, and falls back for an unseen code', () => {
    const projection = projectRecording(part1, undefined, 600_000);
    const original = projection.vehicles[0];
    const renamed = {
      ...original,
      vehicle: { ...original.vehicle, synthetic_code: 'ANY-CODE' },
    };
    const a = assessVehicle(original, T0 + 600_000, T0);
    const b = assessVehicle(renamed, T0 + 600_000, T0);
    expect(b.conclusion.title).toBe(a.conclusion.title);
    expect(b.conclusion.text).toBe(a.conclusion.text);
    expect(b.conclusion.key).toBe(a.conclusion.key);
    expect(b.unknown).toBe(a.unknown);

    const invented = {
      ...original.findings[0],
      code: 'INVENTED_OBSERVATION',
      threshold: 'made-up threshold: value > 5',
      compared_values: { made_up_value: 7 },
    } as FindingView;
    expect(titleForFinding(invented)).toBe('Invented observation');
    expect(keyRowForFinding(invented)).toBeNull();
  });

  it('names both open findings and keeps both pairs of times', () => {
    const projection = projectRecording(part1, undefined, 600_000);
    const stallVehicle = projection.vehicles.find((vehicle) =>
      vehicle.findings.some((finding) => finding.code === 'DOWNLOAD_STALLED'),
    )!;
    const stall = stallVehicle.findings.find((finding) => finding.code === 'DOWNLOAD_STALLED')!;
    const retries: FindingView = {
      ...stall,
      occurrence_id: 'occ_second_open_finding',
      code: 'EXCESSIVE_RETRIES',
      severity: 'MEDIUM',
      first_seen_sim_ms: T0 + 450_000,
      detected_sim_ms: T0 + 470_000,
      compared_values: {},
    };
    const result = stallVehicle.result!;
    const vehicle: VehicleAtPosition = {
      ...stallVehicle,
      findings: [stall, retries],
      result: {
        ...result,
        findings: [stall, retries],
        checks: result.checks.map((check) =>
          check.code === 'EXCESSIVE_RETRIES'
            ? {
                ...check,
                result: 'FAILED' as const,
                reason_code: 'FINDING_OPEN' as const,
                reason: 'Two open findings are named.',
                occurrence_id: retries.occurrence_id,
              }
            : check,
        ),
      },
    };
    const assessment = assessVehicle(vehicle, T0 + 600_000, T0);
    expect(assessment.openFindings).toHaveLength(2);
    expect(assessment.conclusion.title).toBe('Download stalled and Too many retries');
    expect(assessment.conclusion.text).toContain('No new bytes for 200 s');
    expect(assessment.conclusion.detail).toContain(
      'Download stalled: High severity, since t = 400 s, confirmed at t = 520 s.',
    );
    expect(assessment.conclusion.detail).toContain(
      'Too many retries: Medium severity, since t = 450 s, confirmed at t = 470 s.',
    );
  });

  it('shows a verification failure as a critical finding', () => {
    const projection = projectRecording(part1, undefined, 600_000);
    const stallVehicle = projection.vehicles.find((vehicle) =>
      vehicle.findings.some((finding) => finding.code === 'DOWNLOAD_STALLED'),
    )!;
    const base = stallVehicle.findings[0];
    const verification: FindingView = {
      ...base,
      occurrence_id: 'occ_verification_failed',
      code: 'VERIFICATION_FAILED',
      severity: 'CRITICAL',
      classification: 'OBSERVED_SYMPTOM',
      first_seen_sim_ms: T0 + 860_000,
      detected_sim_ms: T0 + 860_000,
      compared_values: { stage: 'FAILED', failure_code: 'VERIFICATION_FAILED' },
      threshold: 'the delivered final report carries failure_code VERIFICATION_FAILED',
      suggested_next_check: 'Do not install. Ask whether the package can be downloaded again.',
      uncertainty: 'The vehicle reports that the package check failed.',
    };
    expect(titleForFinding(verification)).toBe('Verification failed');
    expect(findingCodeTitle('VERIFICATION_FAILED')).toBe('Verification failed');
    const vehicle: VehicleAtPosition = {
      ...stallVehicle,
      findings: [verification],
      result: {
        ...stallVehicle.result!,
        findings: [verification],
        assessment: 'ABNORMAL',
      },
    };
    const assessment = assessVehicle(vehicle, T0 + 900_000, T0);
    expect(assessment.assessment).toBe('ABNORMAL');
    expect(assessment.conclusion.title).toBe('Verification failed');
    expect(assessment.conclusion.text).toBe('The vehicle reported that the package check failed.');
    expect(assessment.conclusion.detail).toBe(
      'Critical severity, since t = 860 s, confirmed at t = 860 s',
    );
    expect(assessment.conclusion.key).toBe('last');
  });

  it('shows no browser-side download forecast', () => {
    expect(movingNote('DOWNLOADING')).toBe('No time estimate');
    expect(movingNote('VERIFYING')).toBe('Download finished');
    const projection = projectRecording(part1, undefined, 600_000);
    const assessments = projection.vehicles.map((vehicle) =>
      assessVehicle(vehicle, T0 + 600_000, T0),
    );
    for (const assessment of assessments) {
      expect(assessment).not.toHaveProperty('etaMs');
    }
  });
});
