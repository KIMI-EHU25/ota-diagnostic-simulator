/**
 * The one state a source publishes and the controls it may support.
 *
 * The page reads only this state and calls only these methods. A recorded
 * adapter and a live adapter (later) implement the same small interface.
 */

import type { SyntheticVehicleCode, VehicleAtPosition, VehicleDetail } from '@/contracts';
import type { SourceWords } from './words';

export type SourceStatus = 'loading' | 'error' | 'ready';

/**
 * The recorded page is offline; a live source reports the link separately from report age.
 * 'elsewhere': another window of this browser has the live connection.
 */
export type SourceLink =
  'none' | 'live' | 'reconnecting' | 'elsewhere' | 'restart-paused' | 'ended';

/** 'waiting': nothing was sent, the vehicle stands at the shared stop until the others come. */
export type CommandOutcome = 'done' | 'refused' | 'not-confirmed' | 'waiting';

export interface VehicleCommandResult {
  vehicleId: string;
  outcome: CommandOutcome;
  reason: string | null;
}
export type CommandResult = readonly VehicleCommandResult[];

/** The two forms in which a source can save the report of a vehicle. */
export type ReportFormat = 'html' | 'json';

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
  /** The shared position; null while the vehicles are at different virtual times. */
  positionMs: number | null;
  /** Virtual time of each vehicle, keyed by synthetic code (same as positionMs for the recording). */
  vehiclePositionMs: Readonly<Record<SyntheticVehicleCode, number | null>>;
  /** Whether the link is live. Independent of the age of a vehicle's reports. */
  link: SourceLink;
  /** Engine simulation ms at which t = 0 starts. */
  timeOriginSimMs: number | null;
  paused: boolean;
  ended: boolean;
  speed: number;
  /** Shared chart axis; a source may reveal a longer horizon only after it is known. */
  axisMaxMs: number;
  vehicles: readonly VehicleAtPosition[];
  capabilities: SourceCapabilities;
  provenance: SourceProvenance | null;
  /** Every word that differs between the recorded page and a live page. */
  words: SourceWords;
  /** Session ids behind the vehicle cards; only a live source has them. */
  vehicleSessionIds?: Readonly<Record<SyntheticVehicleCode, string>>;
  /** The three session ids of this run, known as soon as the run is created/opened. */
  runIds?: readonly string[] | null;
  /** True while some session of the present run is still CREATED. */
  hasUnstarted?: boolean;
  /** Results of a start made by the source itself (click, retry, automatic retry). */
  lastResults?: CommandResult | null;
  lastCommand?: string | null;
  /**
   * Estimated virtual time until the download is complete, by synthetic code; null while
   * there is no estimate.  A source without estimates leaves it out.
   */
  remainingMs?: Readonly<Record<SyntheticVehicleCode, number | null>>;
  /** Clock time (epoch ms) of the last message; of the oldest values while some are not current. */
  lastMessageAt?: number | null;
  /** Some vehicles stand at the shared stop and others have not reached it yet. */
  sharedStop?: SharedStop | null;
  /** Only a source that was opened with one session: that vehicle with its whole history. */
  detail?: VehicleDetail | null;
  /** A refusal of a new run beside the still-usable open run. */
  notice?: string | null;
}

export interface SharedStop {
  sim_ms: number;
  /** Synthetic codes of the vehicles that are still before the stop. */
  missing: readonly string[];
  /** One of them is running, so it arrives by itself. */
  coming: boolean;
}

export interface ComparisonSource {
  subscribe(listener: () => void): () => void;
  getState(): SourceState;

  play(): CommandResult | Promise<CommandResult> | void;
  pause(): CommandResult | Promise<CommandResult> | void;
  seek(positionMs: number): CommandResult | Promise<CommandResult> | void;
  seekToEnd(): CommandResult | Promise<CommandResult> | void;
  setSpeed(multiplier: number): CommandResult | Promise<CommandResult> | void;
  restart(): CommandResult | Promise<CommandResult> | void;
  retry(): CommandResult | Promise<CommandResult> | void;
  /** Start only one vehicle that is still CREATED (a refused start can be made up for). */
  startVehicle?(vehicleId: string): Promise<CommandResult>;
  /** Play for every vehicle, also for those that wait at the shared stop. */
  playWithoutWaiting?(): Promise<CommandResult>;
  dismissNotice?(): void;
  /** Save the report of one vehicle as a file. */
  saveReport?(vehicleId: string, format: ReportFormat): Promise<CommandResult>;
  /** Take the live connection from the window that has it. */
  continueHere?(): void;
  dispose(): void;
}
