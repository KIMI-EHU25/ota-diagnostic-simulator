/**
 * Something that is read from the backend now and then: the overview, a page of the history.
 *
 * It knows what was read last, when that was, and why the newest try brought nothing.  An old
 * answer stays and keeps its time; it is never shown as if it were from now.  While the window
 * is hidden nothing is asked.
 */

import { ask, ticks } from './ask';
import { isObject, serverWords } from './report';
import { thisWindow, type BrowserWindow } from './windows';

/** How often a page looks again while there is a reason to. */
export const AGAIN_MS = 5_000;

export interface ReadingProblem {
  /** Nobody answered; or somebody did, and it was a refusal or could not be used. */
  kind: 'offline' | 'refused';
  /** In the words of the server, where it has any. */
  words: string;
  status: number | null;
}

export interface ReadingState<T> {
  data: T | null;
  /** When `data` was read: by the clock for the person, in `ticks` for its age. */
  readAt: { clock: number; ticks: number } | null;
  problem: ReadingProblem | null;
  busy: boolean;
}

export interface Reading<T> {
  getState(): ReadingState<T>;
  subscribe(listener: () => void): () => void;
  read(): Promise<void>;
  dispose(): void;
}

export interface ReadingOptions<T> {
  path: string;
  /** Checks the answer and takes what the page needs; throws when something does not fit. */
  parse(body: unknown): T;
  /** True when what was read can change by itself, so that the page looks again. */
  changes(data: T): boolean;
  baseUrl?: string;
  fetchImpl?: typeof fetch;
  browserWindow?: Pick<BrowserWindow, 'visible' | 'watch'>;
}

const UNREACHABLE = [502, 504];
/** The backend answers, but it has no database at the moment. */
const UNAVAILABLE = 503;

export function createReading<T>(options: ReadingOptions<T>): Reading<T> {
  const base = (options.baseUrl ?? '/api/v1').replace(/\/$/, '');
  const fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
  const browserWindow = options.browserWindow ?? thisWindow();
  const listeners = new Set<() => void>();
  const ending = new AbortController();
  let state: ReadingState<T> = { data: null, readAt: null, problem: null, busy: false };
  let underWay: Promise<void> | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;

  function set(change: Partial<ReadingState<T>>): void {
    if (ending.signal.aborted) return;
    state = { ...state, ...change };
    for (const listener of [...listeners]) listener();
  }

  /** A failed try is repeated as well: nobody has to press a button when the backend is back. */
  function lookAgainLater(): void {
    clearTimeout(timer);
    if (ending.signal.aborted || !browserWindow.visible()) return;
    const passing = state.problem?.kind === 'offline' || state.problem?.status === UNAVAILABLE;
    if (passing || (state.data !== null && options.changes(state.data)))
      timer = setTimeout(() => void read(), AGAIN_MS);
  }

  async function once(): Promise<void> {
    set({ busy: true });
    try {
      const answer = await ask(
        fetchImpl,
        `${base}${options.path}`,
        { headers: { Accept: 'application/json' }, signal: ending.signal },
        async (response) => {
          if (response.ok) return { body: (await response.json()) as unknown };
          return { status: response.status, words: await serverWords(response) };
        },
      );
      if ('body' in answer) {
        const readAt = { clock: Date.now(), ticks: ticks() };
        try {
          set({ data: options.parse(answer.body), readAt, problem: null });
        } catch {
          const words = 'The answer of the backend does not fit this page.';
          set({ problem: { kind: 'refused', words, status: null } });
        }
      } else {
        const kind = UNREACHABLE.includes(answer.status) ? 'offline' : 'refused';
        set({ problem: { kind, words: answer.words, status: answer.status } });
      }
    } catch {
      set({ problem: { kind: 'offline', words: '', status: null } });
    } finally {
      set({ busy: false });
      lookAgainLater();
    }
  }

  /** Only one question at a time: who asks meanwhile gets the same answer. */
  function read(): Promise<void> {
    if (ending.signal.aborted) return Promise.resolve();
    clearTimeout(timer);
    underWay ??= once().finally(() => {
      underWay = null;
    });
    return underWay;
  }

  const unwatch = browserWindow.watch({
    shown: () => void read(),
    hidden: () => clearTimeout(timer),
    used: () => undefined,
  });

  return {
    getState: () => state,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    read,
    dispose() {
      ending.abort();
      clearTimeout(timer);
      unwatch();
      listeners.clear();
    },
  };
}

// ---------------------------------------------------------------------------
// Checked fields
// ---------------------------------------------------------------------------

export class DoesNotFit extends Error {}

export function part(value: unknown): Record<string, unknown> {
  if (!isObject(value)) throw new DoesNotFit();
  return value;
}
export function listOf<T>(value: unknown, read: (item: unknown) => T): T[] {
  if (!Array.isArray(value)) throw new DoesNotFit();
  return value.map(read);
}
export function textOf(value: unknown): string {
  if (typeof value !== 'string' || value === '') throw new DoesNotFit();
  return value;
}
export function countOf(value: unknown): number {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0) throw new DoesNotFit();
  return value;
}
export function oneOf<T extends string>(value: unknown, known: readonly T[]): T {
  if (!known.includes(value as T)) throw new DoesNotFit();
  return value as T;
}
export function orNull<T>(value: unknown, read: (value: unknown) => T): T | null {
  return value === null ? null : read(value);
}
/** A moment of the clock, in milliseconds. */
export function momentOf(value: unknown): number {
  const at = Date.parse(textOf(value));
  if (Number.isNaN(at)) throw new DoesNotFit();
  return at;
}
