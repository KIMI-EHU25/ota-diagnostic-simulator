import type { CommandResult } from '@/source';

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export type AddressRun =
  | { kind: 'none' }
  | { kind: 'invalid' }
  | { kind: 'run'; ids: readonly string[] }
  | { kind: 'vehicle'; id: string; run: readonly string[] | null }
  | { kind: 'history'; cursor: string | null };

/**
 * Read `?run=ID,ID,ID`; nothing is a valid run unless it is exactly three different ids.
 * `?session=ID` is one vehicle; a run beside it is the way back.  `?view=history` is the list of
 * all sessions, and a cursor beside it is one of its pages.  Nothing else is an address.
 */
export function readRunAddress(search: string): AddressRun {
  const query = new URLSearchParams(search);
  const names = [...query.keys()].sort().join(' ');
  if (!/^(|run|session|run session|view|cursor view)$/.test(names)) return { kind: 'invalid' };
  const view = query.get('view');
  if (view !== null)
    return view === 'history'
      ? { kind: 'history', cursor: query.get('cursor') }
      : { kind: 'invalid' };
  const id = query.get('session')?.trim();
  if (id !== undefined) {
    if (!UUID.test(id)) return { kind: 'invalid' };
    const run = readRun(query.get('run'));
    return { kind: 'vehicle', id, run: run.kind === 'run' ? run.ids : null };
  }
  return readRun(query.get('run'));
}

function readRun(raw: string | null): Exclude<AddressRun, { kind: 'vehicle' | 'history' }> {
  if (raw === null) return { kind: 'none' };
  const ids = raw.split(',').map((id) => id.trim());
  if (ids.length !== 3 || ids.some((id) => !UUID.test(id)) || new Set(ids).size !== 3) {
    return { kind: 'invalid' };
  }
  return { kind: 'run', ids };
}

export function runAddress(ids: readonly string[]): string {
  return `?run=${ids.map(encodeURIComponent).join(',')}`;
}

export function vehicleAddress(id: string, run: readonly string[] | null | undefined): string {
  const back = run?.length === 3 ? `&${runAddress(run).slice(1)}` : '';
  return `?session=${encodeURIComponent(id)}${back}`;
}

/** The newest page of the history, or the one behind a cursor of the server. */
export function historyAddress(cursor: string | null): string {
  return `?view=history${cursor === null ? '' : `&cursor=${encodeURIComponent(cursor)}`}`;
}

/** A second click while one creation is in flight does nothing. */
export class NewRunGate {
  private busy = false;

  async run(create: () => Promise<CommandResult>): Promise<CommandResult | null> {
    if (this.busy) return null;
    this.busy = true;
    try {
      return await create();
    } finally {
      this.busy = false;
    }
  }
}

/**
 * The address follows the present source only.  A source that has been replaced
 * (back button, new comparison, wrong address) can never write its ids.
 */
export class AddressKeeper {
  private source: object | null = null;
  private written: string | null = null;

  setSource(
    source: object,
    ids: readonly string[] | null | undefined,
    currentSearch: string,
    write: (search: string) => void,
  ): void {
    this.source = source;
    const next = ids !== null && ids !== undefined && ids.length === 3 ? runAddress(ids) : null;
    // Known ids count as written only when the address already carries them.
    this.written = next === currentSearch ? next : null;
    this.sync(source, ids, currentSearch, write);
  }

  sync(
    source: object,
    ids: readonly string[] | null | undefined,
    currentSearch: string,
    write: (search: string) => void,
  ): boolean {
    if (source !== this.source) return false;
    if (ids === null || ids === undefined || ids.length !== 3) return false;
    const next = runAddress(ids);
    if (next === this.written || next === currentSearch) {
      this.written = next;
      return false;
    }
    this.written = next;
    write(next);
    return true;
  }
}
