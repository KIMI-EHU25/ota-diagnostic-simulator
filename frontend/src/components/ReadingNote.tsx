/** When something was read, how old it is, and why there is nothing newer. */

import { useEffect, useState, useSyncExternalStore, type ReactNode } from 'react';
import { formatClock } from '@/format';
import { ticks, type Reading, type ReadingState } from '@/source/live';

export function useReading<T>(reading: Reading<T>): ReadingState<T> {
  return useSyncExternalStore(reading.subscribe, reading.getState, reading.getState);
}

/** A part of a page that has nothing to show yet, or nothing at all.  The page has its `h1`. */
export function NothingHere({
  title,
  role = 'status',
  children,
}: {
  title: string;
  role?: 'status' | 'alert';
  children?: ReactNode;
}) {
  return (
    <section className="state-panel" role={role}>
      <h2>{title}</h2>
      {children}
    </section>
  );
}

/** As long as nothing was read: loading, nobody answers, or a refusal in the server's words. */
export function NotRead({
  state: { data, problem },
  what,
  refused = `The ${what} could not be loaded`,
  onRetry,
  action,
}: {
  state: ReadingState<unknown>;
  what: string;
  refused?: string;
  /** Left out where asking again would bring the same answer. */
  onRetry?: () => void;
  action?: ReactNode;
}) {
  if (data !== null) return null;
  if (problem === null) return <NothingHere title={`Loading the ${what}…`} />;
  const offline = problem.kind === 'offline';
  return (
    <NothingHere title={offline ? 'No connection to the backend' : refused} role="alert">
      <p>
        {offline
          ? 'The backend on this computer does not answer, so nothing here can be current.'
          : problem.words}
      </p>
      {onRetry !== undefined && (
        <button type="button" className="btn btn-primary" onClick={onRetry}>
          Try again
        </button>
      )}
      {action}
    </NothingHere>
  );
}

/** Younger than this an answer needs no word about its age. */
const YOUNG_MS = 10_000;

export function ageWords(ms: number): string {
  const seconds = Math.floor(ms / 1000);
  if (seconds < 120) return `${seconds} s old`;
  const minutes = Math.floor(seconds / 60);
  return minutes < 120 ? `${minutes} min old` : `${Math.floor(minutes / 60)} h old`;
}

export function ReadingNote({
  state,
  onRead,
}: {
  state: ReadingState<unknown>;
  onRead: () => void;
}) {
  const [, tick] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => tick((n) => n + 1), 1000);
    return () => clearInterval(timer);
  }, []);
  const { readAt, problem } = state;
  if (readAt === null) return null;
  const age = ticks() - readAt.ticks;
  return (
    <div className="reading-note" data-old={problem !== null || undefined}>
      {problem !== null && (
        <p role="alert">
          <b>
            {problem.kind === 'offline'
              ? 'The backend does not answer.'
              : `Not read again: ${problem.words}`}
          </b>{' '}
          What stands here is not current.
        </p>
      )}
      <p>
        Read at {formatClock(readAt.clock)}, clock time
        {(problem !== null || age >= YOUNG_MS) && (
          <span data-age>, {ageWords(Math.max(0, age))}</span>
        )}
        .{' '}
        <button type="button" className="btn btn-small" disabled={state.busy} onClick={onRead}>
          Read again
        </button>
      </p>
    </div>
  );
}
