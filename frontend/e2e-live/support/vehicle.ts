import type { Page } from '@playwright/test';
import { API, LIVE } from './live';

/** Everything that the page of one vehicle and one column of the comparison both say. */
export interface Said {
  received: string;
  displayed: string;
  throughput: string;
  age: string;
  stage: string;
  assessment: string;
  conclusion: string;
  checks: string[];
  notKnown: string;
  next: string;
}

const post = async (path: string, body?: unknown): Promise<{ id: string }> => {
  const answer = await fetch(`${API}${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!answer.ok) throw new Error(`${path}: ${answer.status} ${await answer.text()}`);
  return (await answer.json()) as { id: string };
};
let made = 0;

/** A session of its own, made and started through the API and not by a page. */
export async function newSession(scenario: string, speed: number | 'instant'): Promise<string> {
  const listed = (await (await fetch(`${API}/scenarios?limit=50`)).json()) as {
    items: { id: string; slug: string }[];
  };
  made += 1;
  const vehicle = await post('/vehicles', {
    synthetic_code: `SYN-ONE-${Date.now().toString(36)}-${made}`,
    profile: 'synthetic-sedan-lr-v1',
    last_confirmed_version: 'SYN-1.4.0',
  });
  const session = await post('/sessions', {
    vehicle_id: vehicle.id,
    scenario_id: listed.items.find((one) => one.slug === scenario)!.id,
    target_version: 'SYN-1.5.0',
    seed: 42,
    speed,
  });
  await post(`/sessions/${session.id}/start`);
  return session.id;
}

export const vehicleUrl = (id: string): string => `${LIVE}?session=${id}`;

/** The requests to the backend, without the numbers in them. */
export function requestsOf(page: Page): string[] {
  const log: string[] = [];
  page.on('request', (r) => {
    const { pathname } = new URL(r.url());
    if (pathname.startsWith('/api/')) log.push(`${r.method()} ${pathname.split('/').at(-1)}`);
  });
  return log;
}

export const fact = (page: Page, name: string) => page.locator(`[data-fact="${name}"]`);
