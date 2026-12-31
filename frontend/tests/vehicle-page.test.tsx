import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { assessVehicle } from '@/diagnosis';
import { policyGroups, runWords } from '@/diagnosis/detail';
import { LiveClient, type LiveSnapshot } from '@/source/live';
import { readLiveVehicle } from '@/source/live/read';
import { readRunAddress, vehicleAddress } from '@/pages/live-runs';
import { VehiclePage } from '@/pages/VehiclePage';
import {
  backend,
  openVehicle,
  upTo,
  vehicles,
  withFinding,
  type Snapshot,
} from './support/vehicle';

const A = '11111111-1111-4111-8111-111111111111';
const B = '22222222-2222-4222-8222-222222222222';
const C = '33333333-3333-4333-8333-333333333333';

/** The page as text, and one part of it by its attribute. */
async function shown(server: ReturnType<typeof backend>) {
  const source = await openVehicle(server);
  await vi.waitFor(() => {
    const { detail, status } = source.getState();
    expect(status === 'error' || detail!.history.read === detail!.history.events).toBe(true);
  });
  const html = renderToStaticMarkup(<VehiclePage source={source} back={<a href="?">Back</a>} />);
  source.dispose();
  const plain = (part: string) =>
    part
      .replace(/<[^>]+>/g, ' ')
      .replace(/&gt;/g, '>')
      .replace(/&quot;|&#x27;/g, "'")
      .replace(/\s+/g, ' ')
      .trim();
  const fact = (name: string) => {
    const [, state, inner] =
      html.match(new RegExp(`data-fact="${name}" data-state="(\\w+)">(.*?)</div>`)) ?? [];
    return { state, text: plain(inner ?? '') };
  };
  const section = (name: string) =>
    plain(html.match(new RegExp(`<section[^>]*"${name}-heading".*?</section>`))?.[0] ?? '');
  return { html, text: plain(html), fact, section, source };
}
const evidenceOf = (state: Snapshot) => (state.evidence as unknown as { state: string }).state;
/** The vehicle that sent its final report. */
const finished = () => {
  const one = vehicles().find((v) => evidenceOf(v.last) === 'FINAL')!;
  return [one.last, one.events] as const;
};
const running = (state: Snapshot) => state.session.runner_state === 'RUNNING';

describe('the address of one vehicle', () => {
  it('names the session, and the run as the way back', () => {
    const search = vehicleAddress(A, [A, B, C]);
    expect(search).toBe(`?session=${A}&run=${A},${B},${C}`);
    expect(readRunAddress(search)).toEqual({ kind: 'vehicle', id: A, run: [A, B, C] });
    expect(readRunAddress(vehicleAddress(A, null))).toEqual({ kind: 'vehicle', id: A, run: null });
  });

  it('a session that is no id is refused, a damaged run only takes the way back', () => {
    expect(readRunAddress('?session=abc')).toEqual({ kind: 'invalid' });
    expect(readRunAddress(`?session=${A}&run=${B}`)).toEqual({ kind: 'vehicle', id: A, run: null });
    expect(readRunAddress(`?run=${A},${B},${C}`)).toEqual({ kind: 'run', ids: [A, B, C] });
  });
});

describe('opening one vehicle', () => {
  it('reads the state and opens one stream, and sends nothing else', async () => {
    const stalled = withFinding('DOWNLOAD_STALLED');
    const server = upTo(stalled, stalled.stateAt(running));
    const { source, html } = await shown(server);
    expect(new Set(server.log)).toEqual(
      new Set([`GET /sessions/${stalled.id}/diagnostics`, `GET /sessions/${stalled.id}/stream`]),
    );
    expect(server.streams).toBe(1);
    expect(source.getState().runIds).toEqual([stalled.id]);
    // Nothing on the page can send a command.
    expect(html).not.toMatch(/>(Play|Pause|10x|30x|60x|120x|Compare 50% Conditions)</);
    await vi.waitFor(() => expect(server.open.size).toBe(0));
  });

  it('a session that is not there: one sentence, no value and no assessment', async () => {
    const server = backend(vehicles()[0].last);
    server.missing = true;
    const { html, text } = await shown(server);
    expect(text).toContain('There is no session with this address on this backend.');
    for (const word of ['data-fact', 'data-assessment', 'Unknown', 'SYN-'])
      expect(html).not.toContain(word);
  });
});

describe('a press on the page of one vehicle', () => {
  it('makes no new run, also when its session is not there', async () => {
    const server = backend(vehicles()[0].last);
    server.missing = true;
    const source = await openVehicle(server);
    expect(source.getState().vehicles).toEqual([]);
    server.log.length = 0;
    await source.play();
    await source.retry();
    await source.startComparison();
    expect(server.log.length).toBeGreaterThan(0);
    expect(server.log.filter((line) => !line.startsWith('GET '))).toEqual([]);
    source.dispose();
  });

  it('after a restart of the backend it names the comparison, not a Play that is not here', async () => {
    const one = vehicles()[0];
    const state = one.stateAt(running);
    state.session.runner_state = 'RESTART_PAUSED';
    const { text } = await shown(upTo(one, state));
    expect(text).toContain('Paused by a backend restart — the comparison can go on with Play');
    expect(text).not.toContain('press Play');
  });
});

describe('the time without reports on the charts', () => {
  it('is drawn while no reports come and after an end without a final one, not otherwise', async () => {
    const lost = withFinding('TELEMETRY_STALE');
    const drawn = async (state: Snapshot) => {
      const { html, source } = await shown(upTo(lost, state));
      return [source.getState().detail!.evidence_state, html.includes('data-silent')];
    };
    expect(await drawn(lost.stateAt((s) => evidenceOf(s) === 'CURRENT'))).toEqual([
      'CURRENT',
      false,
    ]);
    expect(await drawn(lost.stateAt((s) => evidenceOf(s) === 'STALE'))).toEqual(['STALE', true]);
    expect(await drawn(lost.last)).toEqual(['ENDED', true]);
    const { html, source } = await shown(backend(...finished()));
    expect(source.getState().detail!.evidence_state).toBe('FINAL');
    expect(html).not.toContain('data-silent');
  });
});

describe('the values', () => {
  const current = () => {
    const one = withFinding('PROGRESS_REPORTING_MISMATCH');
    return { one, state: one.stateAt((s) => s.readings.stage.value === 'DOWNLOADING') };
  };

  it('each has its time and its age', async () => {
    const { one, state } = current();
    const { fact } = await shown(upTo(one, state));
    const at = state.readings.retries.at_sim_ms as number;
    const age = (state.evaluated_sim_ms - at) / 1000;
    for (const name of ['version', 'stage', 'connection', 'received', 'bytes', 'throughput'])
      expect(fact(name)).toMatchObject({ state: 'CURRENT' });
    expect(fact('throughput').text).toMatch(
      new RegExp(`10 Mbps reported at t = ${(at - 40_000) / 1000} s, ${age} s old$`),
    );
    expect(fact('target').text).toContain('SYN-1.5.0');
    expect(fact('storage').text).toContain('64,000 MB');
  });

  it('a measured zero, not reported, not applicable and unknown all look different', async () => {
    const { one, state } = current();
    const none = { value: null, at_sim_ms: null, last: null };
    state.readings.throughput_mbps.value = '0';
    state.readings.latency_ms = { state: 'NOT_REPORTED', ...none };
    state.readings.eta_ms = { state: 'NOT_APPLICABLE', ...none };
    state.readings.storage_available_bytes = {
      state: 'UNKNOWN',
      ...none,
      last: { value: 0, at_sim_ms: 40_000 },
    };
    const { fact, section } = await shown(upTo(one, state));
    expect(fact('throughput').text).toMatch(/● 0 Mbps reported at/);
    expect(fact('latency').text).toMatch(/○ Not reported the last report leaves this value out$/);
    expect(fact('eta').text).toMatch(/– Not applicable/);
    expect(fact('storage').text).toMatch(/\? Unknown now was 0 MB at t = 0 s$/);
    const looks = ['throughput', 'latency', 'eta', 'storage'].map((name) => fact(name).state);
    expect(looks).toEqual(['CURRENT', 'NOT_REPORTED', 'NOT_APPLICABLE', 'UNKNOWN']);
    for (const name of ['latency', 'eta']) expect(fact(name).text).not.toMatch(/\d/);
    expect(section('unknown')).toContain('No present value for: latency, free storage.');
  });

  it('while no reports come every value is history with its time', async () => {
    const silent = withFinding('TELEMETRY_STALE');
    const { fact } = await shown(
      upTo(
        silent,
        silent.stateAt((s) => s.evidence.state === 'STALE'),
      ),
    );
    for (const [name, was] of [
      ['stage', 'was Downloading at t = 400 s'],
      ['received', 'was 50 % at t = 400 s'],
      ['throughput', 'was 10 Mbps at t = 400 s'],
      ['connection', 'was Connected at t = 400 s'],
    ])
      expect(fact(name)).toMatchObject({
        state: 'UNKNOWN',
        text: expect.stringContaining(`Unknown now ${was}`) as string,
      });
  });

  it('a report without latency breaks neither page', () => {
    const { state } = current();
    const none = { value: null, at_sim_ms: null, last: null };
    state.readings.latency_ms = { state: 'NOT_REPORTED', ...none };
    const { vehicle } = readLiveVehicle(state as LiveSnapshot, new LiveClient(state.session.id));
    expect(vehicle.latest_report!.latency_ms).toBeNull();
  });

  it('received progress is never rounded up to 100 %', () => {
    const { state } = current();
    const { vehicle } = readLiveVehicle(state as LiveSnapshot, new LiveClient(state.session.id));
    vehicle.latest_report!.retained_bytes = 999_999_999;
    const reading = assessVehicle(vehicle, state.evaluated_sim_ms, 40_000).receivedProgress;
    expect(reading.state === 'current' && reading.value.progress_pct).toBe(99.999);
  });
});

describe('four kinds of statements', () => {
  it('stand under their own headings, facts first and the check last', async () => {
    const stalled = withFinding('DOWNLOAD_STALLED');
    const page = await shown(
      upTo(
        stalled,
        stalled.stateAt((s) => s.findings[0]?.status === 'OPEN'),
      ),
    );
    const places = ['facts', 'assessment', 'unknown', 'next'].map((name) =>
      page.html.indexOf(`id="${name}-heading"`),
    );
    expect(places).toEqual([...places].sort((a, b) => a - b));
    expect(page.section('assessment')).toMatch(/Abnormal Download stalled No new bytes for \d+ s/);
    expect(page.section('unknown')).toContain('No new bytes were reported for the stated time.');
    expect(page.section('next')).toContain('Check whether the vehicle reports another stage');
    // A fact is no conclusion, and what is not known is no finding.
    expect(page.section('facts')).not.toMatch(/stalled|abnormal|normal|check/i);
  });

  it('missing bytes never name a cause', async () => {
    const stalled = withFinding('DOWNLOAD_STALLED');
    const page = await shown(
      upTo(
        stalled,
        stalled.stateAt((s) => s.findings[0]?.status === 'OPEN'),
      ),
    );
    const cause = /wi-?fi|server|unpack|processing|router|internet/i;
    expect(page.section('facts')).not.toMatch(cause);
    expect(page.section('assessment')).not.toMatch(cause);
    // Where such words stand, they say that nothing of it is known, or what to look at.
    expect(page.section('unknown')).toContain(
      'No network, server, vehicle or regional cause is identified.',
    );
  });

  for (const [state, word] of [
    ['NORMAL_SUPPORTED', 'Normal Supported'],
    ['OBSERVING', 'Observing'],
    ['UNKNOWN', 'Unknown'],
    ['ABNORMAL', 'Abnormal'],
  ] as const)
    it(`${word} is named with its reason`, async () => {
      const found = vehicles()
        .map((one) => ({
          one,
          at: one.stateAt(
            (s) => (s.diagnosis as { assessment: string } | null)?.assessment === state,
          ),
        }))
        .find(({ at }) => at !== undefined)!;
      const { html, section } = await shown(upTo(found.one, found.at));
      expect(html).toContain(`data-assessment="${state}"`);
      expect(section('assessment')).toMatch(new RegExp(`concludes ${word} \\S.{20,}`));
    });

  it('a cancelled session with reports: no present value, and no "no report yet"', async () => {
    const { one, state } = (() => {
      const one = withFinding('PROGRESS_REPORTING_MISMATCH');
      return { one, state: one.stateAt((s) => running(s) && s.evidence.state === 'CURRENT') };
    })();
    state.session.runner_state = 'CANCELLED';
    state.evidence.state = 'ENDED';
    for (const [name, reading] of Object.entries(state.readings))
      if (name !== 'eta_ms')
        state.readings[name] = {
          state: 'UNKNOWN',
          value: null,
          at_sim_ms: null,
          last: { value: reading.value, at_sim_ms: reading.at_sim_ms },
        };
    Object.assign(state, { diagnosis: null, diagnosis_missing: 'RUN_ENDED', findings: [] });
    const { text, section } = await shown(upTo(one, state));
    expect(text).toContain('The simulation was cancelled.');
    expect(section('assessment')).toContain(
      'The simulation ended and no final report was received.',
    );
    expect(text).not.toContain('No report has been received yet');
    // The comparison reads the same state and has to say the same.
    const { vehicle } = readLiveVehicle(state as LiveSnapshot, new LiveClient(state.session.id));
    const same = assessVehicle(vehicle, state.evaluated_sim_ms, 40_000);
    expect(same.throughput.state).toBe('unknown');
    expect(same.conclusion.text).toBe('The simulation ended and no final report was received.');
  });
});

describe('the speed', () => {
  const words = async (change: (state: Snapshot) => void) => {
    const one = vehicles()[0];
    const state = one.stateAt(running);
    state.session.requested_speed = 120;
    change(state);
    const source = await openVehicle(upTo(one, state));
    const found = runWords(source.getState().detail!);
    source.dispose();
    return found;
  };

  it('is named as requested and as measured, and only while it runs', async () => {
    expect(await words((s) => (s.session.achieved_speed = 86.94))).toBe(
      'Running. Requested 120x, running at 87x.',
    );
    expect(await words((s) => (s.session.achieved_speed = null))).toBe(
      'Running. Requested 120x, the speed is not measured yet.',
    );
    const paused = await words((s) => {
      Object.assign(s.session, { runner_state: 'OPERATOR_PAUSED', pause_reason: 'BARRIER' });
      s.session.achieved_speed = null;
    });
    expect(paused).toBe('Paused at the common stop of the comparison.');
  });
});

describe('the policy', () => {
  it('shows every setting with unit and operator, from the answer', async () => {
    const one = vehicles()[0];
    const state = structuredClone(one.last);
    const old = { ...state.policy.parameters };
    // Other numbers in the answer are other numbers on the page: none is written into it.
    Object.keys(old).forEach((name, index) => {
      const value = 7001 + index * 13;
      state.policy.parameters[name] = name.endsWith('_ms') ? value * 1000 : value;
    });
    const { section } = await shown(upTo(one, state));
    const text = section('policy');
    Object.keys(old).forEach((name, index) => {
      expect(text).toContain(name);
      expect(text).toContain(String(7001 + index * 13));
    });
    expect(text).toContain(state.policy.version);
    expect(text).toContain(state.policy.hash);
    expect(text).toContain('Where these numbers come from');
  });

  it('says more than, less than, at least and at most as the policy means it', () => {
    const rows = policyGroups(vehicles()[0].last.policy.parameters).flatMap((group) => group.rows);
    const value = (name: string) => rows.find((row) => row.name === name)?.value;
    expect(value('throughput_low_lt_mbps')).toBe('less than 2 Mbps');
    expect(value('throughput_recovery_gte_mbps')).toBe('at least 3 Mbps');
    expect(value('progress_mismatch_gt_pp')).toBe('more than 10 percentage points');
    expect(value('progress_mismatch_clear_lte_pp')).toBe('at most 2 percentage points');
    expect(value('excessive_retries_gt')).toBe('more than 5 retries');
    expect(value('download_stalled_after_ms')).toBe('120 s');
  });

  it('a setting that this page does not know is shown all the same', () => {
    const [group] = policyGroups({ new_rule_after_ms: 9000 });
    expect(group).toEqual({
      title: 'Other settings',
      rows: [{ name: 'new_rule_after_ms', label: 'New rule after ms', value: '9 s' }],
    });
  });
});
