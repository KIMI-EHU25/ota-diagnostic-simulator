/** Positions are integer virtual milliseconds counted from t = 0 (the first download report). */

export function clampPosition(positionMs: number, minMs: number, maxMs: number): number {
  if (!Number.isFinite(positionMs)) return minMs;
  return Math.min(maxMs, Math.max(minMs, positionMs));
}

/**
 * The last step at or before a position. Steps are the engine's 5 s results;
 * a position between two steps shows the earlier result, never a later one.
 */
export function stepIndexAt(steps: readonly { t: number }[], positionMs: number): number {
  let result = -1;
  for (let index = 0; index < steps.length; index += 1) {
    if (steps[index].t * 1000 <= positionMs) result = index;
    else break;
  }
  return result;
}

/** True when a state position has reached a known end. */
export function hasReached(positionMs: number, endMs: number | null): boolean {
  return endMs !== null && positionMs >= endMs;
}
