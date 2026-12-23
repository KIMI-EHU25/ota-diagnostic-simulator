import { describe, expect, it } from 'vitest';
import rawPart1 from '../public/recording/part-1.json';
import rawPart2 from '../public/recording/part-2.json';
import type { FindingView, RecordingPart } from '@/contracts';
import { assessVehicle, keyRowForFinding, titleForFinding } from '@/diagnosis';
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
    expect(byCode.TELEMETRY_STALE.assessment.conclusion.title).toBe('No current reports');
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
    expect(mismatch.etaMs).toBe(200_000);

    expect(stale.unknown).toBe(true);
    for (const reading of [
      stale.ownerDisplay,
      stale.receivedProgress,
      stale.throughput,
      stale.lastStage,
    ]) {
      expect(reading.state).toBe('unknown');
    }
    expect(stale.ageMs).toBe(200_000);
    expect(stale.etaMs).toBeNull();
    if (stale.throughput.state === 'unknown') {
      expect(stale.throughput.last?.value).toBe(10);
      expect(stale.throughput.last?.at_sim_ms).toBe(T0 + 400_000);
    } else {
      throw new Error('stale throughput must not be current');
    }
  });

  it('at 400 s every vehicle has the same normal conclusion and no open finding', () => {
    const projection = projectRecording(part1, undefined, 400_000);
    const assessments = projection.vehicles.map((vehicle) =>
      assessVehicle(vehicle, T0 + 400_000, T0),
    );
    for (const assessment of assessments) {
      expect(assessment.conclusion.title).toBe('No abnormality confirmed');
      expect(assessment.conclusion.text).toBe('Fresh reports, and no rule is met.');
      expect(assessment.conclusion.key).toBeNull();
      expect(assessment.unknown).toBe(false);
      expect(assessment.finding).toBeNull();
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
    expect(assessments.get('UNCONFIRMED')?.conclusion.title).toBe('Unconfirmed');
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
});
