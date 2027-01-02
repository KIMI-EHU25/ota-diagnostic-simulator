/** The list of all sessions, page by page, as the technician may see it. */

import { RUNNER_STATES, type RunnerState } from './types';
import {
  countOf,
  createReading,
  listOf,
  momentOf,
  oneOf,
  orNull,
  part,
  textOf,
  type Reading,
  type ReadingOptions,
} from './reading';

export const OUTCOMES = ['PENDING', 'COMPLETED', 'FAILED', 'CANCELLED', 'UNCONFIRMED'] as const;

export interface SessionRow {
  id: string;
  code: string;
  from: string;
  to: string;
  /** By the clock, in milliseconds; null before the start. */
  startedAt: number | null;
  /** Virtual time since the start of the session. */
  simMs: number;
  runner: RunnerState;
  outcome: (typeof OUTCOMES)[number];
}

export interface SessionPage {
  rows: SessionRow[];
  /** The cursor of the next, older page. */
  next: string | null;
}

export const PAGE_ROWS = 25;
const ENDED: readonly RunnerState[] = ['FINISHED', 'CANCELLED'];
export const isOver = (row: SessionRow): boolean => ENDED.includes(row.runner);

export function readSessionRow(value: unknown): SessionRow {
  const row = part(value);
  return {
    id: textOf(row.id),
    code: textOf(row.synthetic_code),
    from: textOf(row.starting_version),
    to: textOf(row.target_version),
    startedAt: orNull(row.started_at, momentOf),
    simMs: countOf(row.sim_ms),
    runner: oneOf(row.runner_state, RUNNER_STATES),
    outcome: oneOf(row.observed_outcome, OUTCOMES),
  };
}

export type OtherOptions = Pick<ReadingOptions<never>, 'baseUrl' | 'fetchImpl' | 'browserWindow'>;

export function createSessionPage(
  cursor: string | null,
  options: OtherOptions = {},
): Reading<SessionPage> {
  const after = cursor === null ? '' : `&cursor=${encodeURIComponent(cursor)}`;
  return createReading({
    ...options,
    path: `/sessions?limit=${PAGE_ROWS}${after}`,
    parse: (body) => {
      const page = part(body);
      return { rows: listOf(page.items, readSessionRow), next: orNull(page.next_cursor, textOf) };
    },
    changes: ({ rows }) => rows.some(({ runner }) => runner === 'RUNNING'),
  });
}
