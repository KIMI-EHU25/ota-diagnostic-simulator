import { Gone, type Answer } from '@/frame';
import { findIn, type LabApi, type Session, type Speed } from './api';

/** A new vehicle of the lab is always the same; only its code differs. */
export const NEW_VEHICLE = {
  profile: 'synthetic-sedan-lr-v1',
  last_confirmed_version: 'SYN-1.4.0',
} as const;
export const TARGET_VERSION = 'SYN-1.5.0';

export interface Wanted {
  /**
   * The code of a new vehicle, made for this one session, or a known one.  `before` holds the
   * sessions that a known vehicle had when the wish was first sent; `makeSession` fills it.
   */
  vehicle: { code: string } | { id: string; before?: ReadonlySet<string> };
  /**
   * True while this page knows that no request for this wish can still be at work, because the
   * server answered every one.  `makeSession` keeps it, so that the next try does not wait.
   */
  calm?: boolean;
  scenarioId: string;
  target: string;
  seed: number;
  speed: Speed;
}

export type Refused = Extract<Answer<never>, { kind: 'refused' }>;
export type Made<T> =
  | { kind: 'ok'; value: T }
  | Refused
  /** The server cannot be read, so nobody knows; the next try begins with reading. */
  | { kind: 'away' };

/**
 * After this time a request whose answer is lost is no longer at work.  This rests on the
 * backend, which ends both requests after COMMAND_TIMEOUT_SECONDS (5 s, `runner/config.py`);
 * reads that are answered meanwhile prove nothing, because they use other connections.
 */
export const SETTLE_MS = 10_000;
const LOOK_EVERY_MS = 500;

export interface Time {
  now(): number;
  wait(ms: number): Promise<void>;
}
export const realTime = (signal: AbortSignal): Time => ({
  now: () => performance.now(),
  wait: (ms) =>
    new Promise((done, stop) => {
      const timer = setTimeout(done, ms);
      signal.addEventListener('abort', () => {
        clearTimeout(timer);
        stop(new Gone());
      });
    }),
});

const away = { kind: 'away' } as const;

/**
 * Makes one session, and never a second one for the same wish.
 *
 * A new vehicle belongs to one session, so a session of its code is the wanted one.  It may be
 * there from a try before: another window, a reload in the middle, or an answer that was lost.
 * Therefore it reads first; and when something was sent before whose end nobody knows, it reads
 * until that must have ended.  Only then it sends again.
 */
export async function makeSession(
  wanted: Wanted,
  api: LabApi,
  time: Time,
  looking: () => void = () => undefined,
): Promise<Made<Session>> {
  const { vehicle } = wanted;
  const mine = (one: Session): boolean =>
    'code' in vehicle
      ? one.synthetic_code === vehicle.code
      : one.vehicle_id === vehicle.id && vehicle.before?.has(one.id) === false;
  const look = () => findIn(api.sessions, mine);
  /** Looks until it is found or must be there by now. */
  const settle = async (): Promise<Made<Session | null>> => {
    looking();
    const until = time.now() + SETTLE_MS;
    for (;;) {
      const found = await look();
      if (found.kind === 'lost') return away;
      if (found.kind === 'refused' || found.value !== null) return found;
      if (time.now() >= until) return found;
      await time.wait(LOOK_EVERY_MS);
    }
  };

  let vehicleId: string;
  let unsure = false;
  if ('id' in vehicle) {
    vehicleId = vehicle.id;
    if (vehicle.before === undefined) {
      // It can have sessions already; the wanted one is what is not among them.
      const known = new Set<string>();
      const before = await findIn(api.sessions, (one) => {
        if (one.vehicle_id === vehicle.id) known.add(one.id);
        return false;
      });
      if (before.kind !== 'ok') return before.kind === 'lost' ? away : before;
      vehicle.before = known;
      wanted.calm = true;
    } else {
      const there = await look();
      if (there.kind === 'lost') return away;
      if (there.kind === 'refused') return there;
      if (there.value !== null) return { kind: 'ok', value: there.value };
      unsure = wanted.calm !== true;
    }
  } else {
    const there = await look();
    if (there.kind === 'lost') return away;
    if (there.kind === 'refused') return there;
    if (there.value !== null) return { kind: 'ok', value: there.value };
    const made = await api.makeVehicle({ synthetic_code: vehicle.code, ...NEW_VEHICLE });
    if (made.kind === 'refused' && made.status !== 409) return made;
    if (made.kind === 'ok') {
      vehicleId = made.value.id;
      wanted.calm = true;
    } else {
      const found = await findIn(api.vehicles, (one) => one.synthetic_code === vehicle.code);
      if (found.kind === 'lost') return away;
      if (found.kind === 'refused') return found;
      if (found.value !== null) vehicleId = found.value.id;
      else {
        // The code is unique, so a second vehicle cannot come of this.
        const again = await api.makeVehicle({ synthetic_code: vehicle.code, ...NEW_VEHICLE });
        if (again.kind !== 'ok') return again.kind === 'lost' ? away : again;
        vehicleId = again.value.id;
      }
      // Somebody made the vehicle before, so its session may be on the way.
      unsure = wanted.calm !== true;
    }
  }
  for (let turn = 0; ; turn += 1) {
    if (unsure) {
      const found = await settle();
      if (found.kind !== 'ok') return found;
      if (found.value !== null) return { kind: 'ok', value: found.value };
      wanted.calm = true;
    }
    // Two answers lost in a row, and the server can be read: the person decides.
    if (turn === 2) return away;
    wanted.calm = false;
    const made = await api.makeSession({
      vehicle_id: vehicleId,
      scenario_id: wanted.scenarioId,
      target_version: wanted.target,
      seed: wanted.seed,
      speed: wanted.speed,
    });
    // An error of the server, also its time limit, can come when the work was done already; a
    // refusal comes before it.
    wanted.calm = made.kind === 'ok' || (made.kind === 'refused' && made.status < 500);
    if (made.kind !== 'lost') return made;
    unsure = true;
  }
}

/** Starts a session that has not begun; any other state stays as it is. */
export async function startIfNew(session: Session, api: LabApi): Promise<Made<Session>> {
  let now = session;
  for (let turn = 0; turn < 3; turn += 1) {
    if (now.runner_state !== 'CREATED') return { kind: 'ok', value: now };
    const started = await api.command(now.id, 'start');
    if (started.kind === 'ok') return started;
    // The answer is lost, or somebody was faster: the state says what is true.
    if (started.kind === 'refused' && started.status !== 409 && started.status !== 503)
      return started;
    const read = await api.session(now.id);
    if (read.kind === 'lost') return away;
    if (read.kind === 'refused') return read;
    if (started.kind === 'refused' && read.value.runner_state === 'CREATED') return started;
    now = read.value;
  }
  return now.runner_state === 'CREATED' ? away : { kind: 'ok', value: now };
}

/** One window of the browser at a time makes sessions; the others wait and then read. */
export async function alone<T>(signal: AbortSignal, work: () => Promise<T>): Promise<T> {
  if (!('locks' in navigator)) return work();
  try {
    return (await navigator.locks.request('ota-lab-make', { signal }, work)) as T;
  } catch (error) {
    if (signal.aborted) throw new Gone();
    throw error;
  }
}
