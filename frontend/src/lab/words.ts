import type { Refused } from './make';

const thousands = new Intl.NumberFormat('en-US');

const FIELDS: Readonly<Record<string, string>> = {
  'body.seed': 'The seed',
  'body.target_version': 'The target version',
  'body.speed': 'The speed',
  'body.vehicle_id': 'The vehicle',
  'body.scenario_id': 'The preset',
  'body.synthetic_code': 'The vehicle code',
};
const REASONS: Readonly<Record<string, string>> = {
  not_found: 'is not known to the server any more',
  same_as_starting_version: 'is the version that the vehicle has already',
  already_exists: 'exists already',
  greater_than_equal: 'is too small',
  less_than_equal: 'is too large',
  string_pattern_mismatch: 'has characters that are not allowed, or is too long',
};

/** Which fields the server refused, and why, by the name of the field in its answer. */
export function fieldErrors({ details }: Refused): Record<string, string> {
  const errors = Array.isArray(details.errors) ? (details.errors as unknown[]) : [];
  const found: Record<string, string> = {};
  for (const raw of errors) {
    const { location, reason } = raw as { location?: unknown; reason?: unknown };
    if (typeof location !== 'string' || !(location in FIELDS)) continue;
    found[location] =
      `${FIELDS[location]} ${REASONS[String(reason)] ?? 'is not accepted by the server'}.`;
  }
  return found;
}

/** A refusal of the server in words, with what can be done. */
export function refusalWords(refused: Refused): string {
  const { code, details, message } = refused;
  if (code === 'LIMIT_EXCEEDED') {
    const limit = Number(details.limit_value);
    if (details.limit === 'live_sessions')
      return `${thousands.format(limit)} sessions are running, and more are not allowed at the same time. Pause or cancel one of them, or wait until one has ended, and try again.`;
    if (details.limit === 'stored_sessions')
      return `${thousands.format(limit)} sessions are stored, and this is the limit. None is deleted by itself: an operator can remove old ones from the database, or start the backend with a higher OTA_MAX_SESSIONS.`;
  }
  const fields = Object.values(fieldErrors(refused));
  if (fields.length > 0) return fields.join(' ');
  if (code === 'NOT_FOUND') return 'There is no session with this address on this backend.';
  if (code === 'DATABASE_UNAVAILABLE')
    return 'The database does not answer, so the result is not known. Try again: it reads first.';
  return message;
}
