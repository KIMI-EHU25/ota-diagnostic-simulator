import { LIMITS } from './client';

/** The reconnect wait of the reference: 1, 2, 4, ... seconds, capped at 30, with ±20 %. */
export class RetryWait {
  private attempt = 0;

  /** `random` is injectable so the sequence is tested without sleeping. */
  next(random: () => number = Math.random): number {
    const seconds = Math.min(LIMITS.longestWait, LIMITS.firstWait * 2 ** this.attempt);
    this.attempt += 1;
    return seconds * (0.8 + 0.4 * random());
  }

  /** Progress sets the wait back, as in the reference. */
  progress(): void {
    this.attempt = 0;
  }
}
