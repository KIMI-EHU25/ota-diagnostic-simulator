/** The numbers of all sessions, as the server counted them in one moment. */

import {
  DoesNotFit,
  countOf,
  createReading,
  listOf,
  momentOf,
  oneOf,
  orNull,
  part,
  textOf,
  type Reading,
} from './reading';
import { readSessionRow, type OtherOptions, type SessionRow } from './sessions';

const GROUPS = [
  'created',
  'running',
  'paused',
  'completed',
  'failed',
  'unconfirmed',
  'cancelled',
] as const;
export type SessionGroup = (typeof GROUPS)[number];
export const SEVERITIES = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW'] as const;
export type OpenSeverity = (typeof SEVERITIES)[number];

export interface OpenFindingRow {
  sessionId: string;
  code: string;
  vehicle: string;
  severity: OpenSeverity;
}

export interface Overview {
  /** The moment of the numbers, by the clock of the server. */
  asOf: number;
  vehicles: number;
  total: number;
  groups: Record<SessionGroup, number>;
  rates: { denominator: number; completed: string | null; failed: string | null };
  durations: {
    sample: number;
    leftOut: number;
    medianMs: number | null;
    p95Ms: number | null;
  };
  openFindings: { total: number; by: Record<OpenSeverity, number>; named: OpenFindingRow[] };
  recent: SessionRow[];
}

const shareOf = (value: unknown): string => {
  const share = textOf(value);
  if (!/^(100\.0|\d{1,2}\.\d)$/.test(share)) throw new DoesNotFit();
  return share;
};

export function readOverview(body: unknown): Overview {
  const answer = part(body);
  const sessions = part(answer.sessions);
  const rates = part(answer.rates);
  const durations = part(answer.durations);
  const found = part(answer.open_findings);
  const overview: Overview = {
    asOf: momentOf(answer.as_of),
    vehicles: countOf(answer.vehicles),
    total: countOf(sessions.total),
    groups: Object.fromEntries(
      GROUPS.map((name) => [name, countOf(sessions[name])]),
    ) as Overview['groups'],
    rates: {
      denominator: countOf(rates.denominator),
      completed: orNull(rates.completed_pct, shareOf),
      failed: orNull(rates.failed_pct, shareOf),
    },
    durations: {
      sample: countOf(durations.sample),
      leftOut: countOf(durations.left_out),
      medianMs: orNull(durations.median_ms, countOf),
      p95Ms: orNull(durations.p95_ms, countOf),
    },
    openFindings: {
      total: countOf(found.total),
      by: Object.fromEntries(
        SEVERITIES.map((name) => [name, countOf(found[name.toLowerCase()])]),
      ) as Overview['openFindings']['by'],
      named: listOf(found.items, (item) => {
        const one = part(item);
        return {
          sessionId: textOf(one.session_id),
          code: textOf(one.code),
          vehicle: textOf(one.synthetic_code),
          severity: oneOf(one.severity, SEVERITIES),
        };
      }),
    },
    recent: listOf(answer.recent, readSessionRow),
  };
  // A share is there exactly when there is something to divide by.
  const without = overview.rates.denominator === 0;
  if ((overview.rates.completed === null) !== without) throw new DoesNotFit();
  if ((overview.rates.failed === null) !== without) throw new DoesNotFit();
  return overview;
}

export function createOverview(options: OtherOptions = {}): Reading<Overview> {
  return createReading({
    ...options,
    path: '/overview',
    parse: readOverview,
    changes: ({ groups }) => groups.running > 0,
  });
}
