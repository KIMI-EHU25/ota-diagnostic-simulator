/**
 * A small virtual clock for the recorded source. It knows real elapsed time (not the
 * clock on the wall, which can be set while the recording plays),
 * a speed multiplier and how to advance a position; it knows nothing about
 * diagnosis, vehicles or components.
 */

export interface PlaybackClockOptions {
  onDelta: (virtualDeltaMs: number) => void;
  intervalMs?: number;
  now?: () => number;
}

export class PlaybackClock {
  private readonly onDelta: (virtualDeltaMs: number) => void;
  private readonly intervalMs: number;
  private readonly now: () => number;
  private timer: ReturnType<typeof setInterval> | null = null;
  private last: number | null = null;
  private speed = 1;

  constructor(options: PlaybackClockOptions) {
    this.onDelta = options.onDelta;
    this.intervalMs = options.intervalMs ?? 50;
    this.now = options.now ?? (() => performance.now());
  }

  get running(): boolean {
    return this.timer !== null;
  }

  start(speed: number): void {
    this.pause();
    this.speed = speed;
    this.last = this.now();
    this.timer = setInterval(() => this.tick(), this.intervalMs);
  }

  setSpeed(speed: number): void {
    if (this.timer !== null) this.tick();
    this.speed = speed;
  }

  /** Advance once using real elapsed time; useful for tests and for a final flush. */
  tick(): void {
    if (this.timer === null || this.last === null) return;
    const now = this.now();
    const elapsed = Math.max(0, now - this.last);
    this.last = now;
    if (elapsed > 0) this.onDelta(elapsed * this.speed);
  }

  pause(): void {
    if (this.timer !== null) {
      clearInterval(this.timer);
      this.timer = null;
    }
    this.last = null;
  }
}
