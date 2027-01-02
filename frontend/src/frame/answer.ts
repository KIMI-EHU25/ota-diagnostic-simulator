import { ask } from '@/source/live/ask';

/**
 * What became of one request.  `lost` is not a failure: the server may have done it, and
 * nobody here knows.  A page that has to know must read before it asks again.
 */
export type Answer<T> =
  | { kind: 'ok'; value: T }
  | {
      kind: 'refused';
      status: number;
      code: string;
      message: string;
      details: Readonly<Record<string, unknown>>;
    }
  | { kind: 'lost' };

/** The page that asked has been left; nothing may go on. */
export class Gone extends Error {}

const isObject = (raw: unknown): raw is Record<string, unknown> =>
  typeof raw === 'object' && raw !== null && !Array.isArray(raw);

/**
 * One request below /api/v1.  `read` makes the value of a good answer, or null when it is not
 * of the right shape.  An answer that the server of this program cannot have given, such as
 * the page of a proxy, counts as lost.
 */
export async function request<T>(
  path: string,
  read: (raw: unknown) => T | null,
  signal: AbortSignal,
  init: RequestInit = {},
): Promise<Answer<T>> {
  let answer: Answer<T>;
  try {
    answer = await ask(
      fetch,
      `/api/v1${path}`,
      { cache: 'no-store', ...init, signal },
      async (response): Promise<Answer<T>> => {
        const raw: unknown = await response.json();
        if (response.ok) {
          const value = read(raw);
          return value === null ? { kind: 'lost' } : { kind: 'ok', value };
        }
        if (!isObject(raw) || typeof raw.code !== 'string' || typeof raw.message !== 'string')
          return { kind: 'lost' };
        return {
          kind: 'refused',
          status: response.status,
          code: raw.code,
          message: raw.message,
          details: isObject(raw.details) ? raw.details : {},
        };
      },
    );
  } catch {
    answer = { kind: 'lost' };
  }
  if (signal.aborted) throw new Gone();
  return answer;
}

type Kind = 'string' | 'number' | 'object' | 'array' | 'text or null' | 'number or null';
const FITS: Readonly<Record<Kind, (value: unknown) => boolean>> = {
  string: (value) => typeof value === 'string',
  number: (value) => typeof value === 'number',
  object: isObject,
  array: Array.isArray,
  'text or null': (value) => value === null || typeof value === 'string',
  'number or null': (value) => value === null || typeof value === 'number',
};

/** An object with these fields of these kinds, or null. */
export function shaped<T>(raw: unknown, fields: Readonly<Record<string, Kind>>): T | null {
  if (!isObject(raw)) return null;
  return Object.entries(fields).every(([name, kind]) => FITS[kind](raw[name])) ? (raw as T) : null;
}
