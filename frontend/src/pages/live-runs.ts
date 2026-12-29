import type { CommandResult } from '@/source';

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export type AddressRun =
  { kind: 'none' } | { kind: 'invalid' } | { kind: 'run'; ids: readonly string[] };

/** Read `?run=ID,ID,ID`; nothing is a valid run unless it is exactly three different ids. */
export function readRunAddress(search: string): AddressRun {
  const raw = new URLSearchParams(search).get('run');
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
