import { afterEach, describe, expect, it, vi } from 'vitest';
import { PlaybackClock } from '@/playback/clock';
import { clampPosition, hasReached, stepIndexAt } from '@/playback/position';

afterEach(() => {
  vi.useRealTimers();
});

describe('playback clock', () => {
  it('advances by real elapsed time times the selected speed, and stops when paused', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
    const deltas: number[] = [];
    const clock = new PlaybackClock({
      onDelta: (delta) => deltas.push(delta),
      intervalMs: 50,
      now: () => Date.now(),
    });
    clock.start(60);
    vi.advanceTimersByTime(100);
    expect(deltas.reduce((sum, value) => sum + value, 0)).toBe(6000);
    deltas.length = 0;
    clock.setSpeed(10);
    vi.advanceTimersByTime(100);
    expect(deltas.reduce((sum, value) => sum + value, 0)).toBe(1000);
    clock.pause();
    vi.advanceTimersByTime(500);
    expect(deltas.reduce((sum, value) => sum + value, 0)).toBe(1000);
    expect(clock.running).toBe(false);
  });

  it('goes on evenly when the clock of the computer is set forward or back', () => {
    vi.useFakeTimers();
    let virtual = 0;
    const clock = new PlaybackClock({ onDelta: (delta) => (virtual += delta), intervalMs: 50 });
    clock.start(60);
    vi.advanceTimersByTime(100);
    for (const hours of [1, -10]) {
      const before = virtual;
      vi.setSystemTime(Date.now() + hours * 3_600_000);
      vi.advanceTimersByTime(100);
      expect(virtual - before).toBe(6000);
    }
    clock.pause();
  });
});

describe('position helpers', () => {
  const steps = [{ t: 0 }, { t: 5 }, { t: 10 }];

  it('selects the last 5 s step at or before a position, never a later one', () => {
    expect(stepIndexAt(steps, 0)).toBe(0);
    expect(stepIndexAt(steps, 4999)).toBe(0);
    expect(stepIndexAt(steps, 5000)).toBe(1);
    expect(stepIndexAt(steps, 9999)).toBe(1);
    expect(stepIndexAt(steps, 10000)).toBe(2);
    expect(stepIndexAt(steps, 99999)).toBe(2);
  });

  it('clamps positions and recognises a known end only when it is reached', () => {
    expect(clampPosition(-5, 0, 100)).toBe(0);
    expect(clampPosition(50, 0, 100)).toBe(50);
    expect(clampPosition(150, 0, 100)).toBe(100);
    expect(hasReached(100, 100)).toBe(true);
    expect(hasReached(99, 100)).toBe(false);
    expect(hasReached(100, null)).toBe(false);
  });
});
