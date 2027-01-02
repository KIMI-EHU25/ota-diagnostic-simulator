/** The addresses of the lab.  Nothing else is one. */
export type LabAddress =
  | { kind: 'form' }
  | { kind: 'control'; id: string }
  | { kind: 'launch'; code: string }
  | { kind: 'invalid' };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const CODE = /^SYN-[0-9A-Z]{10}$/;

export function readLabAddress(search: string): LabAddress {
  const given = [...new URLSearchParams(search)];
  if (given.length === 0) return { kind: 'form' };
  if (given.length > 1) return { kind: 'invalid' };
  const [name, value] = given[0];
  if (name === 'session' && UUID.test(value)) return { kind: 'control', id: value };
  if (name === 'launch' && CODE.test(value)) return { kind: 'launch', code: value };
  return { kind: 'invalid' };
}

const SIGNS = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ';

/** A vehicle code that says nothing about what will happen to the vehicle. */
export function neutralCode(): string {
  let code = '';
  // 252 is the largest multiple of 36 in a byte; above it some signs would come more often.
  while (code.length < 10)
    for (const byte of crypto.getRandomValues(new Uint8Array(16)))
      if (byte < 252 && code.length < 10) code += SIGNS[byte % 36];
  return `SYN-${code}`;
}
