// @vitest-environment node
import { spawn } from 'node:child_process';
import path from 'node:path';
import { expect, test } from 'vitest';
import { createLiveSource } from '@/source/live';

const BASE = process.env.BASE!;
const PID = Number(process.env.BACKEND_PID);
const PORT = new URL(BASE).port;
const ROOT = path.resolve(process.cwd(), '..');
const PYTHON = path.join(ROOT, '.venv/bin/python');
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(predicate: () => boolean | Promise<boolean>, ms: number): Promise<boolean> {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    try {
      if (await predicate()) return true;
    } catch {
      /* not ready yet */
    }
    await sleep(50);
  }
  return false;
}

test('live source against the real backend: create, stop, speed, resume, kill -9, restart, end', async () => {
  const source = createLiveSource({ baseUrl: BASE, speed: 120 });
  let restarted: ReturnType<typeof spawn> | null = null;
  try {
    const starts = await source.startComparison();
    expect(starts.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(
      await until(() => source.getState().positionMs === 600000 && source.getState().paused, 30000),
    ).toBe(true);
    const atStop = source.getState();
    expect(atStop.link).toBe('live');
    expect(atStop.vehicles).toHaveLength(3);
    const readings = atStop.vehicles.map((v) => ({
      owner: v.latest_report?.displayed_progress_pct,
      retained: v.latest_report?.retained_bytes,
      mbps: v.latest_report?.throughput_mbps,
      age: v.latest_report?.source_sim_ms,
      assessment: v.result?.assessment,
    }));
    expect(readings).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ owner: '50', retained: 500000000, mbps: '0' }),
        expect.objectContaining({ owner: '50', retained: 750000000, mbps: '10' }),
        expect.objectContaining({ owner: '50', retained: 500000000, mbps: '10', age: 440000 }),
      ]),
    );
    expect(readings.every((r) => r.assessment !== undefined)).toBe(true);
    expect((await source.setSpeed(60)).map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect((await source.play()).map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    await until(
      () => Object.values(source.getState().vehiclePositionMs).some((p) => p > 600000),
      10000,
    );
    await sleep(250);
    process.kill(PID, 'SIGKILL');
    expect(await until(() => source.getState().link === 'reconnecting', 15000)).toBe(true);
    restarted = spawn(
      PYTHON,
      ['-m', 'uvicorn', 'ota_sim.api.app:app', '--host', '127.0.0.1', '--port', PORT],
      {
        cwd: ROOT,
        env: process.env,
        stdio: 'ignore',
      },
    );
    expect(await until(async () => (await fetch(`${BASE}/health/ready`)).ok, 30000)).toBe(true);
    expect(await until(() => source.getState().link !== 'reconnecting', 30000)).toBe(true);
    await sleep(150);
    const beforePlay = Math.max(
      ...Object.values(source.getState().vehiclePositionMs).filter((p): p is number => p !== null),
    );
    const afterRestart = await source.play();
    expect(afterRestart.map((r) => r.outcome)).toEqual(['done', 'done', 'done']);
    expect(
      await until(
        () =>
          Object.values(source.getState().vehiclePositionMs).every(
            (p) => p !== null && p > beforePlay + 500,
          ),
        12000,
      ),
    ).toBe(true);
    await source.setSpeed(120);
    expect(await until(() => source.getState().ended, 40000)).toBe(true);
    const ended = source.getState();
    expect(ended.vehicles.map((v) => v.observed_outcome).sort()).toEqual([
      'COMPLETED',
      'FAILED',
      'UNCONFIRMED',
    ]);
    expect(['ended', 'none']).toContain(ended.link);
    expect(ended.vehicles.every((v) => v.result?.assessment !== 'FINE')).toBe(true);
  } finally {
    source.dispose();
    restarted?.kill('SIGKILL');
    try {
      process.kill(PID, 'SIGKILL');
    } catch {
      /* the first process is already gone */
    }
  }
}, 150000);
