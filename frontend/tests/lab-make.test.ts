import { describe, expect, it } from 'vitest';
import { Gone, type Answer } from '@/frame';
import type { LabApi, Session, Vehicle } from '@/lab/api';
import { makeSession, SETTLE_MS, startIfNew, type Made, type Wanted } from '@/lab/make';

/**
 * A server that loses answers: before it has done the work, after it, or long after the page
 * has given up.  Time is virtual.
 */
type Fate =
  'ok' | 'lost before' | 'lost after' | { doneAfter: number } | { refuse: number; done?: true };

function server(fates: Fate[] = []) {
  let now = 0;
  const later: { at: number; work: () => void }[] = [];
  const vehicles: Vehicle[] = [];
  const sessions: Session[] = [];
  const sent: string[] = [];
  let away = false;
  const pass = (ms: number) => {
    now += ms;
    for (const one of later.filter(({ at }) => at <= now)) one.work();
    later.splice(0, later.length, ...later.filter(({ at }) => at > now));
  };
  const time = { now: () => now, wait: async (ms: number) => pass(ms) };
  async function send<T>(name: string, work: () => Answer<T>): Promise<Answer<T>> {
    sent.push(name);
    pass(5);
    if (away) return { kind: 'lost' };
    const fate = fates.shift() ?? 'ok';
    if (fate === 'ok') return work();
    if (fate === 'lost before') return { kind: 'lost' };
    if (fate === 'lost after') {
      work();
      return { kind: 'lost' };
    }
    if ('refuse' in fate && fate.done) work();
    if ('refuse' in fate)
      return { kind: 'refused', status: fate.refuse, code: 'X', message: 'No.', details: {} };
    later.push({ at: now + fate.doneAfter, work });
    return { kind: 'lost' };
  }
  const read = async <T>(value: () => T): Promise<Answer<T>> => {
    pass(5);
    return away ? { kind: 'lost' } : { kind: 'ok', value: value() };
  };
  const page = <T>(items: readonly T[], cursor: string | null) => {
    // Two in a page, newest first, so that the search has to turn pages.
    const from = Number(cursor ?? 0);
    const all = [...items].reverse();
    return {
      items: all.slice(from, from + 2),
      next_cursor: from + 2 < all.length ? String(from + 2) : null,
    };
  };
  const api = {
    vehicles: (cursor: string | null = null) => read(() => page(vehicles, cursor)),
    sessions: (cursor: string | null = null) => read(() => page(sessions, cursor)),
    session: (id: string) => read(() => ({ ...sessions.find((one) => one.id === id)! })),
    makeVehicle: (body: { synthetic_code: string }) =>
      send('vehicle', () => {
        if (vehicles.some((one) => one.synthetic_code === body.synthetic_code))
          return { kind: 'refused', status: 409, code: 'CONFLICT', message: '', details: {} };
        const made = { id: `v${vehicles.length}`, ...body } as Vehicle;
        vehicles.push(made);
        return { kind: 'ok', value: made };
      }),
    makeSession: ({ vehicle_id }: { vehicle_id: string }) =>
      send('session', () => {
        const code = vehicles.find((one) => one.id === vehicle_id)!.synthetic_code;
        const made = {
          id: `s${sessions.length}`,
          vehicle_id,
          synthetic_code: code,
          runner_state: 'CREATED',
        } as Session;
        sessions.push(made);
        return { kind: 'ok', value: { ...made } };
      }),
    command: (id: string, name: string) =>
      send(name, () => {
        const one = sessions.find((session) => session.id === id)!;
        one.runner_state = 'RUNNING';
        return { kind: 'ok', value: { ...one } };
      }),
  } as unknown as LabApi;
  return {
    api,
    time,
    vehicles,
    sessions,
    sent,
    go: (gone: boolean) => (away = gone),
  };
}

const CODE = 'SYN-0123456789';
const wish = (vehicle: Wanted['vehicle'] = { code: CODE }): Wanted => ({
  vehicle,
  scenarioId: 'x',
  target: 'SYN-1.5.0',
  seed: 42,
  speed: 60,
});
const others = (one: ReturnType<typeof server>, count: number) => {
  for (let index = 0; index < count; index += 1) {
    one.vehicles.push({ id: `old${index}`, synthetic_code: `SYN-OLD-${index}` } as Vehicle);
    one.sessions.push({
      id: `olds${index}`,
      vehicle_id: `old${index}`,
      synthetic_code: `SYN-OLD-${index}`,
      runner_state: 'FINISHED',
    } as Session);
  }
};
const mine = (one: ReturnType<typeof server>, code = CODE) =>
  one.sessions.filter((session) => session.synthetic_code === code);
const launch = async (one: ReturnType<typeof server>, wanted = wish()): Promise<Made<Session>> => {
  const made = await makeSession(wanted, one.api, one.time);
  return made.kind === 'ok' ? startIfNew(made.value, one.api) : made;
};

describe('one wish makes one session', () => {
  it('without trouble: one vehicle, one session, one start, and no waiting', async () => {
    const one = server();
    others(one, 5);
    const made = await launch(one);
    expect(made).toMatchObject({ kind: 'ok', value: { runner_state: 'RUNNING' } });
    expect(one.sent).toEqual(['vehicle', 'session', 'start']);
    expect(one.time.now()).toBeLessThan(200);
  });

  it('the same address again finds it and sends nothing', async () => {
    const one = server();
    await launch(one);
    others(one, 5);
    one.sent.splice(0);
    expect((await launch(one)).kind).toBe('ok');
    expect(one.sent).toEqual([]);
  });

  it.each<[string, Fate[]]>([
    ['vehicle not made', ['lost before']],
    ['vehicle made', ['lost after']],
    ['session not made', ['ok', 'lost before']],
    ['session made', ['ok', 'lost after']],
    ['session made 9 s later', ['ok', { doneAfter: 9_000 }]],
    ['not started', ['ok', 'ok', 'lost before']],
    ['started', ['ok', 'ok', 'lost after']],
    ['all three made', ['lost after', 'lost after', 'lost after']],
  ])('the answer is lost, %s', async (_name, fates) => {
    const one = server(fates);
    const made = await launch(one);
    expect(made).toMatchObject({ kind: 'ok', value: { runner_state: 'RUNNING' } });
    expect(mine(one)).toHaveLength(1);
    expect(one.vehicles).toHaveLength(1);
  });

  it('a reload in the middle: the request of the page before is still at work', async () => {
    const one = server(['ok', { doneAfter: 8_000 }]);
    const first = { ...one.time, wait: () => Promise.reject(new Gone()) };
    await expect(makeSession(wish(), one.api, first)).rejects.toThrow(Gone);
    expect(mine(one)).toHaveLength(0);
    const made = await launch(one);
    expect(made.kind).toBe('ok');
    expect(mine(one)).toHaveLength(1);
  });

  it('a refused start leaves the one session waiting, and the next try starts it', async () => {
    const one = server(['ok', 'ok', { refuse: 429 }]);
    expect(await launch(one)).toMatchObject({ kind: 'refused', status: 429 });
    expect(mine(one).map((session) => session.runner_state)).toEqual(['CREATED']);
    expect((await launch(one)).kind).toBe('ok');
    expect(mine(one).map((session) => session.runner_state)).toEqual(['RUNNING']);
  });

  it('after a clear refusal the next try does not wait, after a lost answer it does', async () => {
    for (const [fate, waits] of [
      [{ refuse: 429 }, false],
      [{ refuse: 503 }, true],
    ] as const) {
      for (const wanted of [wish(), wish({ id: 'old0' })]) {
        const one = server('code' in wanted.vehicle ? ['ok', fate] : [fate]);
        others(one, 1);
        expect((await launch(one, wanted)).kind).toBe('refused');
        const then = one.time.now();
        expect((await launch(one, wanted)).kind).toBe('ok');
        expect(one.time.now() - then >= SETTLE_MS).toBe(waits);
      }
    }
  });

  it('a session that has begun or ended is left as it is', async () => {
    for (const state of ['OPERATOR_PAUSED', 'RESTART_PAUSED', 'FINISHED', 'CANCELLED'] as const) {
      const one = server();
      await makeSession(wish(), one.api, one.time);
      one.sessions[0].runner_state = state;
      one.sent.splice(0);
      expect(await launch(one)).toMatchObject({ kind: 'ok', value: { runner_state: state } });
      expect(one.sent).toEqual([]);
    }
  });

  it('a known vehicle: its older sessions are not the wanted one, a lost one is', async () => {
    const one = server(['lost after']);
    others(one, 3);
    const wanted = wish({ id: 'old1' });
    const made = await makeSession(wanted, one.api, one.time);
    expect(made).toMatchObject({ kind: 'ok', value: { id: 's3', vehicle_id: 'old1' } });
    expect(mine(one, 'SYN-OLD-1')).toHaveLength(2);
    // The same wish again finds it and does not take it for an older one.
    expect(await makeSession(wanted, one.api, one.time)).toMatchObject({ value: { id: 's3' } });
    expect(mine(one, 'SYN-OLD-1')).toHaveLength(2);
  });

  it('whatever is lost, in 3,000 random ways: never two, and the next try ends well', async () => {
    let state = 7;
    const random = (below: number) => {
      state = (state * 48_271) % 2_147_483_647;
      return state % below;
    };
    const fate = (): Fate => {
      const one = random(8);
      if (one < 3) return 'ok';
      if (one === 3) return 'lost before';
      if (one === 4) return 'lost after';
      if (one === 5) return { refuse: [429, 503, 500][random(3)] };
      // The commit happened and its confirmation did not come.
      if (one === 6) return { refuse: 503, done: true };
      return { doneAfter: random(SETTLE_MS - 1_000) };
    };
    const ends: Record<string, number> = {};
    for (let round = 0; round < 3_000; round += 1) {
      const one = server(Array.from({ length: random(9) }, fate));
      others(one, random(4));
      const isNew = random(2) === 0 || one.vehicles.length === 0;
      const wanted = isNew ? wish() : wish({ id: 'old0' });
      const code = isNew ? CODE : 'SYN-OLD-0';
      const before = mine(one, code).length;
      for (let turn = 0; turn < 4; turn += 1) {
        const made = await launch(one, wanted);
        ends[made.kind] = (ends[made.kind] ?? 0) + 1;
        one.go(random(3) === 0);
        await one.time.wait(random(3_000));
      }
      one.go(false);
      for (let turn = 0; turn < 8; turn += 1) if ((await launch(one, wanted)).kind === 'ok') break;
      await one.time.wait(SETTLE_MS);
      expect(mine(one, code).length - before, `round ${round}`).toBe(1);
      if (isNew) expect(one.vehicles.filter((v) => v.synthetic_code === code)).toHaveLength(1);
    }
    for (const kind of ['ok', 'refused', 'away']) expect(ends[kind]).toBeGreaterThan(500);
  });
});
