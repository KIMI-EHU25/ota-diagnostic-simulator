import { request, shaped, type Answer } from '@/frame';

/** What the lab may ask for.  Only the lab: a preset says what will happen to the vehicle. */

export interface Scenario {
  id: string;
  slug: string;
  version: number;
  title: string;
  config: ScenarioConfig;
}
export interface ScenarioConfig {
  package_size_bytes: number;
  bandwidth_mbps: string;
  idle_ms: number;
  update_available_ms: number;
  precheck_ms: number;
  connecting_ms: number;
  verification_ms: number;
  ready_hold_ms: number;
  installation_ms: number;
  post_install_check_ms: number;
  faults: {
    transfer_freeze: { at_download_ms: number; timeout_ms: number } | null;
    display_freeze: {
      at_download_ms: number;
      until_download_ms: number;
      frozen_pct: string;
    } | null;
    telemetry_suppression: {
      after_download_ms: number;
      resume_at_download_ms: number | null;
    } | null;
    network_outages: readonly unknown[];
    checkpoint_losses: readonly unknown[];
    verification_failure: boolean;
    post_install_check_failure: boolean;
  };
}
export interface Vehicle {
  id: string;
  synthetic_code: string;
  profile: string;
  last_confirmed_version: string;
}
export type Speed = 1 | 5 | 10 | 30 | 60 | 120 | 'instant';
export const SPEEDS: readonly Speed[] = [1, 5, 10, 30, 60, 120, 'instant'];
export type RunnerState =
  'CREATED' | 'RUNNING' | 'OPERATOR_PAUSED' | 'RESTART_PAUSED' | 'FINISHED' | 'CANCELLED';
export interface Session {
  id: string;
  vehicle_id: string;
  synthetic_code: string;
  starting_version: string;
  target_version: string;
  runner_state: RunnerState;
  pause_reason: string | null;
  requested_speed: Speed;
  achieved_speed: number | null;
  sim_ms: number;
}
export type Command = 'start' | 'pause' | 'resume' | 'cancel';
export interface ListPage<T> {
  items: readonly T[];
  next_cursor: string | null;
}

const isScenario = (raw: unknown) =>
  shaped<Scenario>(raw, {
    id: 'string',
    slug: 'string',
    version: 'number',
    title: 'string',
    config: 'object',
  });
const isVehicle = (raw: unknown) =>
  shaped<Vehicle>(raw, {
    id: 'string',
    synthetic_code: 'string',
    last_confirmed_version: 'string',
  });
const isSession = (raw: unknown) =>
  shaped<Session>(raw, {
    id: 'string',
    vehicle_id: 'string',
    synthetic_code: 'string',
    runner_state: 'string',
    pause_reason: 'text or null',
    achieved_speed: 'number or null',
    sim_ms: 'number',
  });
const pageOf =
  <T>(one: (raw: unknown) => T | null) =>
  (raw: unknown): ListPage<T> | null => {
    const page = shaped<ListPage<T>>(raw, { items: 'array', next_cursor: 'text or null' });
    return page !== null && page.items.every((item) => one(item) !== null) ? page : null;
  };

const list = (path: string, cursor: string | null, limit = 200) =>
  `${path}?limit=${limit}${cursor === null ? '' : `&cursor=${encodeURIComponent(cursor)}`}`;
const sending = (method: string, body?: unknown): RequestInit => ({
  method,
  ...(body === undefined
    ? {}
    : { headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) }),
});

/** All requests of the lab, for one page that can be left at any moment. */
export function labApi(signal: AbortSignal) {
  const one = (id: string) => `/sessions/${encodeURIComponent(id)}`;
  return {
    scenarios: () => request('/scenarios?limit=200', pageOf(isScenario), signal),
    vehicles: (cursor: string | null = null) =>
      request(list('/vehicles', cursor), pageOf(isVehicle), signal),
    sessions: (cursor: string | null = null, limit?: number) =>
      request(list('/sessions', cursor, limit), pageOf(isSession), signal),
    session: (id: string) => request(one(id), isSession, signal),
    makeVehicle: (body: {
      synthetic_code: string;
      profile: string;
      last_confirmed_version: string;
    }) => request('/vehicles', isVehicle, signal, sending('POST', body)),
    makeSession: (body: {
      vehicle_id: string;
      scenario_id: string;
      target_version: string;
      seed: number;
      speed: Speed;
    }) => request('/sessions', isSession, signal, sending('POST', body)),
    command: (id: string, name: Command) =>
      request(`${one(id)}/${name}`, isSession, signal, sending('POST')),
    setSpeed: (id: string, speed: Speed) =>
      request(`${one(id)}/speed`, isSession, signal, sending('PATCH', { speed })),
  };
}
export type LabApi = ReturnType<typeof labApi>;

/** The first one in a list of any length that fits; `lost` when a page of it did not come. */
export async function findIn<T>(
  read: (cursor: string | null) => Promise<Answer<ListPage<T>>>,
  fits: (one: T) => boolean,
): Promise<Answer<T | null>> {
  let cursor: string | null = null;
  for (;;) {
    const page: Answer<ListPage<T>> = await read(cursor);
    if (page.kind !== 'ok') return page;
    const found = page.value.items.find(fits);
    if (found !== undefined) return { kind: 'ok', value: found };
    cursor = page.value.next_cursor;
    if (cursor === null) return { kind: 'ok', value: null };
  }
}
