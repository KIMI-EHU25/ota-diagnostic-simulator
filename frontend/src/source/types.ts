/**
 * The one state a source publishes and the controls it may support.
 *
 * The page reads only this state and calls only these methods. A recorded
 * adapter and a live adapter (later) implement the same small interface.
 */

import type { VehicleAtPosition } from '@/contracts';

export type SourceStatus = 'loading' | 'error' | 'ready';

export interface SourceCheckpoint {
  id: string;
  label: string;
  /** null means "the end", which may only be discovered by asking the source. */
  positionMs: number | null;
}

export interface SourceCapabilities {
  seek: boolean;
  speeds: readonly number[];
  restart: boolean;
  checkpoints: readonly SourceCheckpoint[];
}

export interface SourceProvenance {
  policyVersion: string;
  policyHash: string;
  engineVersion: string;
}

export interface SourceState {
  status: SourceStatus;
  /** A safe, human-readable failure message. Never a URL, SQL or stack trace. */
  error: string | null;
  positionMs: number;
  /** Engine simulation ms at which t = 0 starts. */
  timeOriginSimMs: number;
  paused: boolean;
  ended: boolean;
  speed: number;
  /** Shared chart axis; a source may reveal a longer horizon only after it is known. */
  axisMaxMs: number;
  vehicles: readonly VehicleAtPosition[];
  capabilities: SourceCapabilities;
  provenance: SourceProvenance | null;
}

export interface ComparisonSource {
  subscribe(listener: () => void): () => void;
  getState(): SourceState;

  play(): void;
  pause(): void;
  seek(positionMs: number): void;
  seekToEnd(): void;
  setSpeed(multiplier: number): void;
  restart(): void;
  retry(): void;
  dispose(): void;
}
