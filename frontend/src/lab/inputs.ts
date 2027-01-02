import type { Speed } from './api';

/** The inputs as the person sees them; nothing of them leaves the lab but by the API. */
export interface Inputs {
  preset: string;
  recovery: boolean;
  seed: string;
  /** The ID of a known vehicle, or null for a new one. */
  vehicleId: string | null;
  target: string;
  speed: Speed;
}

export const MAX_SEED = 2_147_483_647;
const IDENTIFIER = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

export type Errors = Partial<Record<'seed' | 'vehicle' | 'target', string>>;

/** The same rules as the API has.  It checks again and has the last word. */
export function checkInputs(
  { seed, target, vehicleId }: Pick<Inputs, 'seed' | 'target' | 'vehicleId'>,
  startingVersion: string | null,
): Errors {
  const errors: Errors = {};
  if (!/^\d+$/.test(seed)) errors.seed = 'The seed is a whole number without a sign.';
  else if (Number(seed) > MAX_SEED) errors.seed = 'The seed is at most 2,147,483,647.';
  if (vehicleId === '') errors.vehicle = 'Choose a vehicle from the list.';
  if (!IDENTIFIER.test(target))
    errors.target =
      'Letters, digits and . _ - are allowed, at most 64, and the first is a letter or a digit.';
  else if (target === startingVersion)
    errors.target = `The vehicle has ${target} already; an update needs another version.`;
  return errors;
}
