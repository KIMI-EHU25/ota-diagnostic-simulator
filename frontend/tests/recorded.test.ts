import { describe, expect, it, vi } from 'vitest';
import rawPart1 from '../public/recording/part-1.json';
import rawPart2 from '../public/recording/part-2.json';
import type { RecordingPart } from '@/contracts';
import { createRecordedSource, projectRecording } from '@/source/recorded';

const part1 = rawPart1 as unknown as RecordingPart;
const part2 = rawPart2 as unknown as RecordingPart;
const T0 = part1.t0_sim_ms;

describe('recorded release projection', () => {
  it('part 1 stops at t = 600 and contains no outcome or later step', () => {
    expect(part1.to_t).toBe(600);
    expect(part1.end).toBeUndefined();
    expect(part1.steps.every((step) => step.t <= 600)).toBe(true);
    expect(part1.reports.every((report) => report.delivered_sim_ms <= T0 + 600_000)).toBe(true);
    expect(part1.events.every((event) => event.sim_ms <= T0 + 600_000)).toBe(true);
    const raw = JSON.stringify(part1);
    expect(raw).not.toContain('observed_outcome');
    expect(raw).not.toContain('"UNCONFIRMED"');
    expect(raw).not.toContain('"COMPLETED"');
    expect(raw).not.toContain('"TRANSFER_TIMEOUT"');
  });

  it('at 600 s sees reports through 600 only and never reveals the end', () => {
    const projection = projectRecording(part1, undefined, 600_000);
    expect(projection.axisMaxMs).toBe(600_000);
    expect(projection.ended).toBe(false);
    expect(projection.endPositionMs).toBeNull();
    for (const vehicle of projection.vehicles) {
      expect(vehicle.observed_outcome).toBeNull();
      expect(vehicle.reports.every((report) => report.delivered_sim_ms <= T0 + 600_000)).toBe(true);
    }
  });

  it('passing 600 can reveal the longer axis, but going back hides the cached part again', () => {
    const atBarrier = projectRecording(part1, part2, 600_000);
    const freshBarrier = projectRecording(part1, undefined, 600_000);
    expect(JSON.stringify(atBarrier)).toBe(JSON.stringify(freshBarrier));
    expect(atBarrier.axisMaxMs).toBe(600_000);
    expect(atBarrier.ended).toBe(false);

    const justPast = projectRecording(part1, part2, 600_001);
    expect(justPast.axisMaxMs).toBe(1_055_000);
    expect(justPast.ended).toBe(false);
    for (const vehicle of justPast.vehicles) expect(vehicle.observed_outcome).toBeNull();

    const backAt400 = projectRecording(part1, part2, 400_000);
    expect(backAt400.axisMaxMs).toBe(600_000);
    expect(JSON.stringify(backAt400)).toBe(
      JSON.stringify(projectRecording(part1, undefined, 400_000)),
    );
  });

  it('reveals the three observed outcomes only at the recorded end', () => {
    const end = projectRecording(part1, part2, 1_055_000);
    expect(end.ended).toBe(true);
    expect(end.axisMaxMs).toBe(1_055_000);
    expect(
      Object.fromEntries(
        end.vehicles.map((vehicle) => [vehicle.vehicle.synthetic_code, vehicle.observed_outcome]),
      ),
    ).toEqual({
      'SYN-VEH-101': 'COMPLETED',
      'SYN-VEH-102': 'FAILED',
      'SYN-VEH-103': 'UNCONFIRMED',
    });
    const unconfirmed = end.vehicles.find((vehicle) => vehicle.observed_outcome === 'UNCONFIRMED')!;
    expect(unconfirmed.latest_report?.delivered_sim_ms).toBe(T0 + 400_000);
  });

  it('the 400 s step has no finding and all three results are the same normal summary', () => {
    const projection = projectRecording(part1, undefined, 400_000);
    for (const vehicle of projection.vehicles) {
      expect(vehicle.latest_report?.retained_bytes).toBe(500_000_000);
      expect(vehicle.latest_report?.displayed_progress_pct).toBe('50.000');
      expect(vehicle.latest_report?.throughput_mbps).toBe('10.000');
      expect(vehicle.result?.summary).toBe('NORMAL_OPERATION');
      expect(vehicle.result?.findings).toEqual([]);
      expect(vehicle.findings).toEqual([]);
    }
    expect(projection.vehicles).toHaveLength(3);
  });

  it('every result carries the engine assessment, checks in fixed order and suspended ids', () => {
    const ruleOrder = [
      'TELEMETRY_STALE',
      'EXCESSIVE_RETRIES',
      'DOWNLOAD_STALLED',
      'NETWORK_THROUGHPUT_LOW',
      'PROGRESS_REPORTING_MISMATCH',
    ];
    for (const part of [part1, part2]) {
      expect(part.format).toBe('ota-recording/2');
      for (const step of part.steps) {
        for (const result of step.results) {
          expect(['ABNORMAL', 'NORMAL_SUPPORTED', 'OBSERVING', 'UNKNOWN']).toContain(
            result.assessment,
          );
          expect(result.checks.map((check) => check.code).slice(0, 5)).toEqual(ruleOrder);
          expect(result.checks.length === 5 || result.checks.length === 6).toBe(true);
          expect(Array.isArray(result.suspended)).toBe(true);
        }
      }
    }
    const barrier = projectRecording(part1, undefined, 600_000);
    const checks = barrier.vehicles[0].result!.checks;
    expect(
      checks.every((check) => typeof check.reason === 'string' && check.reason.length > 0),
    ).toBe(true);
    expect(barrier.vehicles[0].result!.suspended).toEqual([]);
  });

  it('refuses an older or unknown recording format for either part', async () => {
    const fakeResponse = (body: unknown): Response =>
      new Response(JSON.stringify(body), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      });

    async function loadWith(badPart: 1 | 2, badFormat: string): Promise<void> {
      const fetchImpl = (async (input: RequestInfo | URL) => {
        const url =
          typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
        const part = url.endsWith('part-2.json') ? 2 : 1;
        if (part === badPart)
          return fakeResponse({ ...(part === 1 ? part1 : part2), format: badFormat });
        return fakeResponse(part === 1 ? part1 : part2);
      }) as typeof fetch;
      const source = createRecordedSource({
        baseUrl: 'https://recording.invalid/recording/',
        fetchImpl,
      });
      if (badPart === 1) {
        // The first part is validated when it loads; the page refuses it at once.
        await vi.waitFor(() => expect(source.getState().status).toBe('error'));
      } else {
        await vi.waitFor(() => expect(source.getState().status).toBe('ready'));
        source.seekToEnd();
        await vi.waitFor(() => expect(source.getState().status).toBe('error'));
      }
      expect(source.getState().error).toBe(
        badPart === 1
          ? 'The recorded comparison could not be loaded.'
          : 'The rest of the recording could not be loaded.',
      );
      source.dispose();
    }

    await loadWith(1, 'ota-recording/1');
    await loadWith(1, 'ota-recording/9');
    await loadWith(2, 'ota-recording/1');
    await loadWith(2, 'ota-recording/9');
  });

  it('a connection that dies without a word ends in words and a repetition; a slow one is left alone', async () => {
    vi.useFakeTimers();
    try {
      const encoder = new TextEncoder();
      const texts = [part1, part2].map((part) => encoder.encode(JSON.stringify(part)));
      let pause = 0;
      let pieces = 1;
      /** The part in `pieces`, each after `pause`; with 0 pieces the headers and nothing more. */
      const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit) => {
        const whole = texts[String(input).endsWith('part-2.json') ? 1 : 0];
        const size = Math.ceil(whole.length / Math.max(1, pieces));
        let sent = 0;
        return new Response(
          new ReadableStream<Uint8Array>({
            start(controller) {
              init?.signal?.addEventListener('abort', () => controller.error(init.signal!.reason));
            },
            async pull(controller) {
              if (pieces === 0) return new Promise(() => undefined);
              await new Promise((resolve) => setTimeout(resolve, pause));
              controller.enqueue(whole.subarray(sent, sent + size));
              sent += size;
              if (sent >= whole.length) controller.close();
            },
          }),
        );
      }) as typeof fetch;
      const source = createRecordedSource({ baseUrl: 'https://recording.invalid/', fetchImpl });
      await vi.advanceTimersByTimeAsync(100);
      expect(source.getState().status).toBe('ready');
      pieces = 0;
      source.seekToEnd();
      await vi.advanceTimersByTimeAsync(29_000);
      expect(source.getState().status).toBe('loading');
      await vi.advanceTimersByTimeAsync(1_100);
      expect(source.getState().status).toBe('error');
      expect(source.getState().error).toBe('The rest of the recording could not be loaded.');
      // 20 s between the pieces, 160 s in all: slow, but alive.
      pieces = 8;
      pause = 20_000;
      source.retry();
      await vi.advanceTimersByTimeAsync(150_000);
      expect(source.getState().status).toBe('loading');
      await vi.advanceTimersByTimeAsync(15_000);
      expect(source.getState().status).toBe('ready');
      expect(source.getState().ended).toBe(true);
      source.dispose();
    } finally {
      vi.useRealTimers();
    }
  });
});
