/**
 * One window of the browser has the streams.
 *
 * A browser opens six connections to one address and a run takes three for its streams, so
 * with a second set of streams the next command waits without an answer.  All windows of the
 * browser therefore share one turn, whatever run each of them shows.  Two Web Locks keep it:
 *   turn     belongs to the window shown or opened last; a newer window takes it away, and
 *            one that is only used gets it when no other has it
 *   streams  is held while connections are open, so a window opens its own only after the
 *            window before it has closed its
 * The browser gives both back when a window is closed or crashes.  Where it has no Web Locks
 * or refuses them, every visible window follows its run, and only the limit on waiting for
 * an answer helps.
 */

const TURN = 'ota-live-turn';
const STREAMS = 'ota-live-streams';
/** The person can be back in one window before the browser has done with the closed one. */
const CLOSING_MS = 500;

/** What the live source has to know about the window it is in. */
export interface BrowserWindow {
  locks: Pick<LockManager, 'request' | 'query'> | null;
  visible(): boolean;
  /** Tells when the window is shown, hidden or used; the answer ends the listening. */
  watch(on: { shown: () => void; hidden: () => void; used: () => void }): () => void;
  /** Hand a file to the person, as a download. */
  save(name: string, content: Blob): void;
}

function download(name: string, content: Blob): void {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(content);
  link.download = name;
  link.click();
  // The browser has taken the file over by then; the address keeps it in memory.
  setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
}

export function thisWindow(): BrowserWindow {
  if (typeof document === 'undefined')
    return {
      locks: null,
      visible: () => true,
      watch: () => () => undefined,
      save: () => undefined,
    };
  const visible = (): boolean => document.visibilityState === 'visible';
  return {
    locks: 'locks' in navigator ? navigator.locks : null,
    visible,
    watch(on) {
      const listening = new AbortController();
      const options = { capture: true, signal: listening.signal };
      document.addEventListener(
        'visibilitychange',
        () => (visible() ? on.shown() : on.hidden()),
        options,
      );
      for (const kind of ['focus', 'click', 'keydown'])
        window.addEventListener(kind, on.used, options);
      return () => listening.abort();
    },
    save: download,
  };
}

export class StreamTurn {
  private readonly locks: BrowserWindow['locks'];
  private hold: AbortController | null = null;

  constructor(locks: BrowserWindow['locks']) {
    this.locks = locks;
  }

  /** True when no window has the streams, or the one that had them was just closing. */
  async free(): Promise<boolean> {
    if (await this.unclaimed()) return true;
    await new Promise((resolve) => setTimeout(resolve, CLOSING_MS));
    return this.unclaimed();
  }

  private async unclaimed(): Promise<boolean> {
    try {
      const held = (await this.locks?.query())?.held ?? [];
      return held.every((lock) => lock.name !== TURN);
    } catch {
      return true;
    }
  }

  /**
   * Take the streams, from another window too, and work until the work is done, `leave` is
   * called or a newer window takes them.  With `onlyIfFree` they are taken from nobody: the
   * browser itself decides at that moment.  True means that another window has them.
   */
  async take(work: (signal: AbortSignal) => Promise<void>, onlyIfFree = false): Promise<boolean> {
    const { locks } = this;
    if (locks === null) return this.alone(work);
    const hold = this.begin();
    try {
      const had = await locks.request(
        TURN,
        onlyIfFree ? { ifAvailable: true } : { steal: true },
        async (lock) => {
          if (lock === null) return false;
          await locks.request(STREAMS, { signal: hold.signal }, () => work(hold.signal));
          return true;
        },
      );
      if (had || this.hold !== hold) return false;
      this.leave();
      return true;
    } catch (error) {
      if (this.hold !== hold) return false;
      // A lock that is taken away ends its request with this error; any other is a refusal.
      if (!(error instanceof DOMException) || error.name !== 'AbortError') return this.alone(work);
      this.leave();
      return true;
    }
  }

  /** Work without the locks: no other window gives anything up for it. */
  async alone(work: (signal: AbortSignal) => Promise<void>): Promise<boolean> {
    await work(this.begin().signal);
    return false;
  }

  leave(): void {
    this.hold?.abort();
    this.hold = null;
  }

  private begin(): AbortController {
    this.leave();
    this.hold = new AbortController();
    return this.hold;
  }
}
