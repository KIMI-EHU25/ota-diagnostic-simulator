/** Milliseconds that go on evenly: the clock on the wall can be set, and then it jumps. */
export const ticks = (): number => performance.now();

/** Nothing waits longer than this for an answer; then the page says so. */
export const ANSWER_MS = 10_000;

/** The server took the request and gave no answer in time: nobody knows what it did. */
export class NoAnswer extends Error {}

/** Somebody else answered, a sign-in page for example: nobody knows what the server did. */
export class StrangeAnswer extends Error {}

/**
 * One request and what `read` makes of its answer, both before `until` (in `ticks`).  Without an answer
 * in time the request is ended, so that its connection is free for the next one.
 */
export async function ask<T>(
  fetchImpl: typeof fetch,
  url: string,
  init: RequestInit & { signal: AbortSignal },
  read: (response: Response) => Promise<T> | T,
  until: number = ticks() + ANSWER_MS,
): Promise<T> {
  const late = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const limit = new Promise<never>((_resolve, reject) => {
    timer = setTimeout(() => {
      reject(new NoAnswer());
      late.abort();
    }, until - ticks());
  });
  try {
    const signal = AbortSignal.any([init.signal, late.signal]);
    return await Promise.race([fetchImpl(url, { ...init, signal }).then(read), limit]);
  } finally {
    clearTimeout(timer);
  }
}
