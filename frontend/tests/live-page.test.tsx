import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { ComparisonPage } from '@/pages/ComparisonPage';
import { CommandResults } from '@/components/CommandResults';
import type { VehicleEntry } from '@/components/MatrixTable';
import { projectRecording } from '@/source/recorded';
import { LIVE_WORDS, RECORDED_WORDS } from '@/source/words';
import type { ComparisonSource, SourceState } from '@/source';
import part1 from '../public/recording/part-1.json';
import part2 from '../public/recording/part-2.json';
import type { RecordingPart } from '@/contracts';

const P1 = part1 as unknown as RecordingPart;
const P2 = part2 as unknown as RecordingPart;
const T0 = P1.t0_sim_ms;

function stateWith(overrides: Partial<SourceState> = {}): SourceState {
  const projection = projectRecording(P1, P2, 600_000);
  const vehicles = projection.vehicles;
  return {
    status: 'ready',
    error: null,
    positionMs: 600_000,
    vehiclePositionMs: Object.fromEntries(vehicles.map((v) => [v.vehicle.synthetic_code, 600_000])),
    link: 'live',
    timeOriginSimMs: T0,
    paused: true,
    ended: false,
    speed: 60,
    axisMaxMs: 1_055_000,
    vehicles,
    capabilities: { seek: false, speeds: [10, 30, 60, 120], restart: false, checkpoints: [] },
    provenance: { policyVersion: '1.1.0', policyHash: 'hash', engineVersion: '0.2.0' },
    words: LIVE_WORDS,
    vehicleSessionIds: Object.fromEntries(
      vehicles.map((v, i) => [v.vehicle.synthetic_code, `session-${i}`]),
    ),
    ...overrides,
  };
}

function sourceFor(state: SourceState): ComparisonSource {
  return {
    subscribe: () => () => undefined,
    getState: () => state,
    play: () => undefined,
    pause: () => undefined,
    seek: () => undefined,
    seekToEnd: () => undefined,
    setSpeed: () => undefined,
    restart: () => undefined,
    retry: () => undefined,
    dispose: () => undefined,
  };
}

describe('a long run', () => {
  it('says under the chart that its beginning is missing, and only there', () => {
    const { vehicles } = stateWith();
    const long = vehicles.map((one, index) => ({ ...one, beginning_left_out: index === 1 }));
    const html = renderToStaticMarkup(
      <ComparisonPage source={sourceFor(stateWith({ vehicles: long }))} />,
    );
    expect(html.match(/the beginning is missing/g)).toHaveLength(1);
    const cell = `data-row="trace" data-vehicle="${long[1].vehicle.synthetic_code}"`;
    expect(html.split(cell)[1].split('</td>')[0]).toContain('the beginning is missing');
  });
});

describe('a source that is not the recording uses its own words', () => {
  it('live mark, notice, loading, error and empty words come from the source', () => {
    const loading = renderToStaticMarkup(
      <ComparisonPage source={sourceFor(stateWith({ vehicles: [], status: 'loading' }))} />,
    );
    expect(loading).toContain('Local live simulation, synthetic data');
    expect(loading).toContain('Loading the live comparison');
    expect(loading).not.toContain('Recorded replay');
    expect(loading).not.toContain('Loading the recorded');
    const error = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({ vehicles: [], status: 'error', error: 'The backend answered 503.' }),
        )}
      />,
    );
    expect(error).toContain('The backend answered 503.');
    expect(error).not.toContain('The recorded comparison');
    const empty = renderToStaticMarkup(
      <ComparisonPage source={sourceFor(stateWith({ vehicles: [] }))} />,
    );
    expect(empty).toContain('No vehicles in this live run');
    expect(empty).not.toContain('No vehicles in this recording');
  });

  it('the recorded words stay available to the recorded source unchanged', () => {
    const recorded = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({ words: RECORDED_WORDS, link: 'none', vehicleSessionIds: undefined }),
        )}
      />,
    );
    expect(recorded).toContain('Recorded replay');
    expect(recorded).toContain('Recorded output only; not live monitoring.');
    expect(recorded).toContain('Recording playback controls');
    expect(recorded).not.toContain('Local live simulation');
  });

  it('link has its own place with a word for every live state', () => {
    for (const [link, word] of [
      ['live', 'Live link'],
      ['reconnecting', 'Reconnecting — values are not current'],
      ['restart-paused', 'Paused by a backend restart'],
      ['ended', 'Ended'],
    ] as const) {
      const html = renderToStaticMarkup(<ComparisonPage source={sourceFor(stateWith({ link }))} />);
      expect(html).toContain(`data-link="${link}"`);
      expect(html).toContain(word);
    }
  });

  it('different vehicle times are shown per vehicle and never as t = 0', () => {
    const base = stateWith();
    const vehicles = base.vehicles;
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({
            positionMs: null,
            vehiclePositionMs: Object.fromEntries(
              vehicles.map((v, i) => [v.vehicle.synthetic_code, 590_000 + i * 10_000]),
            ),
          }),
        )}
      />,
    );
    for (const v of vehicles) expect(html).toContain(v.vehicle.synthetic_code);
    expect(html).toContain('t = 590');
    expect(html).toContain('t = 600');
    expect(html).toContain('t = 610');
    expect(html).not.toContain('t = 0 s · virtual time');
  });

  it('before the download starts it says so, not t = 0', () => {
    const base = stateWith();
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({
            timeOriginSimMs: null,
            positionMs: null,
            vehiclePositionMs: Object.fromEntries(
              base.vehicles.map((v) => [v.vehicle.synthetic_code, null]),
            ),
          }),
        )}
      />,
    );
    expect(html).toContain('Download not started.');
    expect(html).not.toContain('t = 0 s');
    expect(html).not.toContain('t = 0');
  });

  it('no report yet says not reported yet and shows no bar or 0', () => {
    const base = stateWith();
    const emptyVehicles = base.vehicles.map((v) => ({
      ...v,
      reports: [],
      latest_report: null,
      result: null,
      findings: [],
      observed_outcome: null,
    }));
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({
            vehicles: emptyVehicles,
            positionMs: 600_000,
            vehiclePositionMs: Object.fromEntries(
              emptyVehicles.map((v) => [v.vehicle.synthetic_code, 600_000]),
            ),
            timeOriginSimMs: T0,
          }),
        )}
      />,
    );
    expect(html).toContain('Not reported yet');
    expect(html).not.toContain('No report yet');
    expect(html).not.toContain('progress-bar');
  });

  it('each command result has a place; not confirmed keeps the reason and a repeat button', () => {
    const state = stateWith();
    const names = state.vehicleSessionIds ?? {};
    const ids = Object.values(names);
    const html = renderToStaticMarkup(
      <CommandResults
        results={[
          { vehicleId: ids[0], outcome: 'done', reason: null },
          { vehicleId: ids[1], outcome: 'refused', reason: 'has already ended' },
          { vehicleId: ids[2], outcome: 'not-confirmed', reason: 'The backend answered 503.' },
        ]}
        vehicleSessionIds={names}
        onRepeat={() => undefined}
      />,
    );
    expect(html).toContain('done');
    expect(html).toContain('refused');
    expect(html).toContain('has already ended');
    expect(html).toContain('not confirmed');
    expect(html).toContain('The backend answered 503.');
    expect(html).toContain('Repeat');
    expect(html).toContain(Object.keys(names)[0]);
  });
});

import { MatrixTable } from '@/components/MatrixTable';
import { TransportDock } from '@/components/TransportDock';
import { assessVehicle } from '@/diagnosis';
import { buildHeadline } from '@/pages/headline';
import { commandResultOf, repeatCommand } from '@/pages/commands';

function entriesAt(at: number, vp: number): VehicleEntry[] {
  const projection = projectRecording(P1, P2, at);
  return projection.vehicles.map((vehicle) => ({
    vehicle,
    assessment: assessVehicle(vehicle, T0 + vp, T0),
  }));
}

describe('table and per-vehicle states', () => {
  it('the table stays with different times, claims no common time and all three columns remain', () => {
    const base = stateWith();
    const vehicles = base.vehicles;
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({
            positionMs: null,
            vehiclePositionMs: Object.fromEntries(
              vehicles.map((v, i) => [v.vehicle.synthetic_code, 590_000 + i * 10_000]),
            ),
          }),
        )}
      />,
    );
    expect(html).toContain('What does the owner see?');
    for (const v of vehicles) expect(html).toContain(`data-vehicle="${v.vehicle.synthetic_code}"`);
    const heads = [
      ...html.matchAll(
        /<th[^>]*class="vehicle-head"[^>]*data-vehicle="([^"]+)"[^>]*>([\s\S]*?)<\/th>/g,
      ),
    ];
    expect(heads).toHaveLength(3);
    for (const [index, head] of heads.entries()) {
      expect(head[2]).toContain('vehicle-time');
      expect(head[2]).toContain(`t = ${590 + index * 10} s`);
    }
    expect(html).not.toContain('Same package, same virtual clock');
    expect(html).not.toContain('Engine result at t =');
    expect(html).toContain('different vehicle times');
    expect(html).not.toContain('<h2>Download not started');
  });

  it('the table stays when all three ended at different times', () => {
    const base = stateWith();
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({
            ended: true,
            link: 'ended',
            positionMs: null,
            vehiclePositionMs: Object.fromEntries(
              base.vehicles.map((v, i) => [v.vehicle.synthetic_code, 905_000 + i * 50_000]),
            ),
          }),
        )}
      />,
    );
    expect(html).toContain('What does the owner see?');
    expect(html).not.toContain('<h2>Download not started');
  });

  it('a vehicle without a time says so in its own column; the table is there for the others', () => {
    const base = stateWith();
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({
            paused: false,
            positionMs: null,
            vehiclePositionMs: Object.fromEntries(
              base.vehicles.map((v, i) => [v.vehicle.synthetic_code, i === 0 ? null : 5_000]),
            ),
          }),
        )}
      />,
    );
    expect(html).not.toContain('All two owners');
    expect(html).toContain('2 of 3 owners');
    expect(html).toContain('What does the owner see?');
    expect(html).toContain('Download not started');
    expect(html).not.toContain('<h2>Download not started');
  });

  it('the whole page says Download not started only when no vehicle has a time', () => {
    const base = stateWith();
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({
            timeOriginSimMs: null,
            positionMs: null,
            vehiclePositionMs: Object.fromEntries(
              base.vehicles.map((v) => [v.vehicle.synthetic_code, null]),
            ),
          }),
        )}
      />,
    );
    expect(html).toContain('<h2>Download not started.</h2>');
    expect(html).not.toContain('What does the owner see?');
  });
});

describe('every new rule has a red test', () => {
  const base = entriesAt(600_000, 600_000);
  const words = LIVE_WORDS;
  const renderTable = (entries: VehicleEntry[]) =>
    renderToStaticMarkup(
      <MatrixTable
        entries={entries}
        positionMs={600_000}
        vehiclePositionMs={Object.fromEntries(
          entries.map((e) => [e.vehicle.vehicle.synthetic_code, 600_000]),
        )}
        axisMaxMs={1_055_000}
        t0SimMs={T0}
        rulesOpen={false}
        onToggleRules={() => undefined}
        provenance={{ policyVersion: '1.1.0', policyHash: 'hash', engineVersion: '0.2.0' }}
        words={words}
      />,
    );

  it('owner bar is absent without a last value', () => {
    const entry = {
      ...base[0],
      assessment: {
        ...base[0].assessment,
        hasReport: true,
        ownerDisplay: { state: 'unknown' as const, last: null },
      },
    };
    const html = renderToStaticMarkup(
      <MatrixTable
        entries={[entry]}
        positionMs={600_000}
        vehiclePositionMs={{ [entry.vehicle.vehicle.synthetic_code]: 600_000 }}
        axisMaxMs={1_055_000}
        t0SimMs={T0}
        rulesOpen={false}
        onToggleRules={() => undefined}
        provenance={null}
        words={words}
      />,
    );
    expect(html).not.toContain('progress-bar progress-owner');
  });

  it('received bar is absent without a last value', () => {
    const entry = {
      ...base[0],
      assessment: {
        ...base[0].assessment,
        hasReport: true,
        receivedProgress: { state: 'unknown' as const, last: null },
      },
    };
    const html = renderToStaticMarkup(
      <MatrixTable
        entries={[entry]}
        positionMs={600_000}
        vehiclePositionMs={{ [entry.vehicle.vehicle.synthetic_code]: 600_000 }}
        axisMaxMs={1_055_000}
        t0SimMs={T0}
        rulesOpen={false}
        onToggleRules={() => undefined}
        provenance={null}
        words={words}
      />,
    );
    expect(html).not.toContain('progress-bar progress-received');
  });

  it('an unknown age is Age not reported, never 0 s', () => {
    const entry = {
      ...base[0],
      assessment: { ...base[0].assessment, hasReport: true, ageMs: null },
    };
    const html = renderToStaticMarkup(
      <MatrixTable
        entries={[entry]}
        positionMs={600_000}
        vehiclePositionMs={{ [entry.vehicle.vehicle.synthetic_code]: 600_000 }}
        axisMaxMs={1_055_000}
        t0SimMs={T0}
        rulesOpen={false}
        onToggleRules={() => undefined}
        provenance={null}
        words={words}
      />,
    );
    expect(html).toContain('Age not reported');
    expect(html).not.toContain('<div class="two"><span class="val">0 s</span>');
  });

  it('the live note under the table is the live word', () => {
    expect(renderTable(base)).toContain('Live output from the local backend.');
    expect(renderTable(base)).not.toContain('Recorded output only');
  });

  it('each vehicle chart uses its own time', () => {
    const withUnknown = entriesAt(500_000, 500_000).map((entry) => ({
      ...entry,
      assessment: { ...entry.assessment, unknown: true },
    }));
    const html = renderToStaticMarkup(
      <MatrixTable
        entries={withUnknown}
        positionMs={null}
        vehiclePositionMs={Object.fromEntries(
          withUnknown.map((e, i) => [e.vehicle.vehicle.synthetic_code, 590_000 + i * 10_000]),
        )}
        axisMaxMs={1_055_000}
        t0SimMs={T0}
        rulesOpen={false}
        onToggleRules={() => undefined}
        provenance={null}
        words={words}
      />,
    );
    expect(html).toContain('through t = 590 s');
    expect(html).toContain('through t = 600 s');
    expect(html).toContain('through t = 610 s');
  });

  it('the title without vehicles comes from the source words', () => {
    expect(buildHeadline([], false, LIVE_WORDS.comparisonTitle).title).toBe('Live comparison');
  });

  it('loading more uses the live source words', () => {
    const html = renderToStaticMarkup(
      <ComparisonPage source={sourceFor(stateWith({ status: 'loading' }))} />,
    );
    expect(html).toContain('Loading the rest of the live run');
    expect(html).not.toContain('Loading the rest of the recording');
  });

  it('the banner error fallback and error page text come from the source', () => {
    const banner = renderToStaticMarkup(
      <ComparisonPage source={sourceFor(stateWith({ status: 'error', error: null }))} />,
    );
    expect(banner).toContain('The live comparison could not continue.');
    const page = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(stateWith({ vehicles: [], status: 'error', error: null }))}
      />,
    );
    expect(page).toContain('The live comparison is unavailable.');
  });

  it('the dock label is the live source word', () => {
    const html = renderToStaticMarkup(<ComparisonPage source={sourceFor(stateWith())} />);
    expect(html).toContain('aria-label="Live simulation controls"');
    expect(html).not.toContain('Recording playback controls');
  });

  it('a checkpoint is never marked current while the shared time is unknown', () => {
    const state = stateWith({
      positionMs: null,
      capabilities: {
        seek: true,
        speeds: [],
        restart: false,
        checkpoints: [{ id: 'b', label: '0 s', positionMs: 0 }],
      },
    });
    const html = renderToStaticMarkup(
      <TransportDock
        state={state}
        actions={{
          play: () => undefined,
          pause: () => undefined,
          seek: () => undefined,
          seekToEnd: () => undefined,
          setSpeed: () => undefined,
          restart: () => undefined,
          changeOrder: () => undefined,
        }}
        canChangeOrder={false}
        orderLabel={null}
      />,
    );
    expect(html).toContain('0 s');
    expect(html).not.toContain('aria-pressed="true"');
  });

  it('a command result value is kept and a void answer is ignored', () => {
    expect(commandResultOf([{ vehicleId: 'a', outcome: 'done', reason: null }])).toHaveLength(1);
    expect(commandResultOf(undefined)).toBeNull();
  });

  it('Repeat asks the source to retry', () => {
    const retry = vi.fn(() => Promise.resolve([]));
    const source = { ...sourceFor(stateWith()), retry } as ComparisonSource;
    repeatCommand(source);
    expect(retry).toHaveBeenCalledTimes(1);
  });
});

import { LiveApp } from '@/live-main';
import { NewRunGate, readRunAddress, runAddress } from '@/pages/live-runs';

describe('the live page address and creation rules', () => {
  const ids = [
    '11111111-1111-4111-8111-111111111111',
    '22222222-2222-4222-8222-222222222222',
    '33333333-3333-4333-8333-333333333333',
  ];

  it('reads and writes ?run=ID,ID,ID', () => {
    expect(readRunAddress('')).toEqual({ kind: 'none' });
    expect(readRunAddress(runAddress(ids))).toEqual({ kind: 'run', ids });
    expect(runAddress(ids)).toBe(`?run=${ids.join(',')}`);
  });

  it('a malformed address is invalid; not three different UUIDs', () => {
    expect(readRunAddress('?run=1,2')).toEqual({ kind: 'invalid' });
    expect(readRunAddress(`?run=${ids[0]},${ids[0]},${ids[1]}`)).toEqual({ kind: 'invalid' });
    expect(readRunAddress('?run=x,y,z')).toEqual({ kind: 'invalid' });
  });

  it('opens with both ways to begin, and sends no command before the click', () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal('fetch', fetchSpy);
    const html = renderToStaticMarkup(<LiveApp />);
    expect(html).toContain('<h1>Overview</h1>');
    expect(html).toContain('Launch Demo Scenario');
    expect(html).toContain('Compare 50% Conditions');
    expect(fetchSpy).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it('a malformed address sends no request and offers a new run', () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal('fetch', fetchSpy);
    const html = renderToStaticMarkup(<LiveApp initialSearch="?run=one,two" />);
    expect(html).toContain('The address is not a run');
    expect(html).toContain('Compare 50% Conditions');
    expect(fetchSpy).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it('a second click while creating runs the creator only once', async () => {
    const gate = new NewRunGate();
    let calls = 0;
    const state: { release?: () => void } = {};
    const create = () => {
      calls += 1;
      return new Promise<never[]>((resolve) => {
        state.release = () => resolve([]);
      });
    };
    const first = gate.run(create as never);
    const second = gate.run(create as never);
    expect(await second).toBeNull();
    state.release?.();
    await first;
    expect(calls).toBe(1);
  });

  it('the results name the command in front of the vehicle', () => {
    const state = stateWith();
    const names = state.vehicleSessionIds ?? {};
    const resultIds = Object.values(names);
    const html = renderToStaticMarkup(
      <CommandResults
        command="Pause"
        results={[
          { vehicleId: resultIds[0], outcome: 'done', reason: null },
          { vehicleId: resultIds[1], outcome: 'refused', reason: 'does not run' },
          { vehicleId: resultIds[2], outcome: 'not-confirmed', reason: 'busy' },
        ]}
        vehicleSessionIds={names}
        onRepeat={() => undefined}
      />,
    );
    expect(html).toContain('Pause:');
    expect(html).toContain('SYN-VEH-101');
    expect(html).toContain('not confirmed');
  });

  it('reconnecting marks the values at the table as not current', () => {
    const html = renderToStaticMarkup(
      <ComparisonPage source={sourceFor(stateWith({ link: 'reconnecting' }))} />,
    );
    expect(html).toContain('data-not-current="true"');
    expect(html).toContain('is-not-current');
    expect(html).toContain('Reconnecting — values are not current');
  });
});

import { TraceChart } from '@/components/TraceChart';
import { AddressKeeper } from '@/pages/live-runs';

describe('address keeper, chart and small points', () => {
  const ids = [
    '11111111-1111-4111-8111-111111111111',
    '22222222-2222-4222-8222-222222222222',
    '33333333-3333-4333-8333-333333333333',
  ];
  it('the address follows the present source only, in all four cases', () => {
    const keeper = new AddressKeeper();
    const a = {};
    const b = {};
    const writes: string[] = [];
    const write = (s: string) => writes.push(s);
    // ids arrive after creation
    keeper.setSource(a, null, '', write);
    keeper.sync(a, ids, '', write);
    expect(writes).toEqual([runAddress(ids)]);
    // the same ids are not pushed again
    keeper.sync(a, ids, runAddress(ids), write);
    expect(writes).toHaveLength(1);
    // a replaced source never writes
    keeper.setSource(b, null, '', write);
    keeper.sync(a, ids, '', write);
    expect(writes).toHaveLength(1);
    keeper.sync(b, ids, '', write);
    expect(writes).toHaveLength(2);
    // known ids are written when the address does not carry them
    const c = {};
    keeper.setSource(c, ids, '', write);
    expect(writes).toContain(runAddress(ids));
    writes.length = 0;
    // a new run from the same source changes the address
    keeper.setSource(b, ids, '', write);
    const other = [ids[1], ids[2], ids[0]];
    keeper.sync(b, other, runAddress(ids), write);
    expect(writes).toContain(runAddress(other));
  });

  it('a refused start is shown with its source results', () => {
    const state = stateWith({
      lastResults: [
        { vehicleId: 'one', outcome: 'done', reason: null },
        { vehicleId: 'two', outcome: 'refused', reason: 'Limit live_sessions reached: 10 of 10.' },
        { vehicleId: 'three', outcome: 'done', reason: null },
      ],
      lastCommand: 'Start',
    });
    const html = renderToStaticMarkup(<ComparisonPage source={sourceFor(state)} />);
    expect(html).toContain('Start:');
    expect(html).toContain('Limit live_sessions reached');
    expect(html).toContain('refused');
  });

  it('the result for play uses the same word as the Play button', () => {
    const state = stateWith({
      lastResults: [{ vehicleId: 'a', outcome: 'done', reason: null }],
      lastCommand: 'Play',
    });
    const html = renderToStaticMarkup(<ComparisonPage source={sourceFor(state)} />);
    expect(html).toContain('Play:');
    expect(html).not.toContain('Continue:');
  });

  it('the dock gives the time range while the times differ and avoids the per-vehicle list', () => {
    const base = stateWith();
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({
            positionMs: null,
            vehiclePositionMs: Object.fromEntries(
              base.vehicles.map((v, i) => [v.vehicle.synthetic_code, 108_000 + i * 1_000]),
            ),
          }),
        )}
      />,
    );
    expect(html).toContain('t = 108 s to 110 s');
    expect(html).toContain('t = 108 s');
  });

  it('a vehicle without a time says Download not started in the dock, not Not reported yet', () => {
    const base = stateWith();
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({
            positionMs: null,
            vehiclePositionMs: Object.fromEntries(
              base.vehicles.map((v, i) => [v.vehicle.synthetic_code, i === 0 ? null : 5_000]),
            ),
          }),
        )}
      />,
    );
    expect(html).toContain('Download not started');
    expect(html).not.toContain('Not reported yet');
  });

  it('one timed vehicle of three is not called all owners and has no one different conditions', () => {
    const base = stateWith();
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(
          stateWith({
            positionMs: null,
            vehiclePositionMs: Object.fromEntries(
              base.vehicles.map((v, i) => [v.vehicle.synthetic_code, i === 0 ? 590_000 : null]),
            ),
          }),
        )}
      />,
    );
    expect(html).not.toContain('All one owners');
    expect(html).not.toContain('one different conditions');
  });

  it('the intro and the wrong-address page share the header mark and notice', () => {
    const intro = renderToStaticMarkup(<LiveApp />);
    const wrong = renderToStaticMarkup(<LiveApp initialSearch="?run=one,two" />);
    for (const html of [intro, wrong]) {
      expect(html).toContain('Local live simulation, synthetic data');
      expect(html).toContain('It does not monitor a vehicle.');
    }
  });

  it('the chart drops reports before t = 0 and never divides by a zero axis', () => {
    const base = entriesAt(600_000, 600_000)[0].vehicle;
    const html = renderToStaticMarkup(
      <TraceChart
        reports={base.reports}
        unknown={false}
        currentSimMs={T0 + 10_000}
        axisMaxMs={0}
        t0SimMs={T0 + 50_000}
        vehicleLabel="SYN-VEH-101"
      />,
    );
    expect(html).not.toContain('NaN');
    expect(html).not.toContain('Infinity');
    const firstLine = html.match(/<polyline[^>]*points="([^"]+)"/)?.[1] ?? '';
    expect(firstLine.length).toBeGreaterThan(0);
    expect(Number(firstLine.split(' ')[0].split(',')[0])).toBeGreaterThanOrEqual(30);
  });
});

describe('five small fixes', () => {
  it('a refused start keeps a button that starts only that vehicle', () => {
    const state = stateWith();
    const names = state.vehicleSessionIds ?? {};
    const resultIds = Object.values(names);
    const html = renderToStaticMarkup(
      <CommandResults
        command="Start"
        results={[
          { vehicleId: resultIds[0], outcome: 'refused', reason: 'Limit reached.' },
          { vehicleId: resultIds[1], outcome: 'done', reason: null },
          { vehicleId: resultIds[2], outcome: 'done', reason: null },
        ]}
        vehicleSessionIds={names}
        onRepeat={() => undefined}
        onStartVehicle={() => undefined}
      />,
    );
    expect(html).toContain('Start this vehicle');
    expect(html).toContain('Limit reached.');
  });

  it('the Play button is available while a refused vehicle is still CREATED', () => {
    const html = renderToStaticMarkup(
      <ComparisonPage
        source={sourceFor(stateWith({ paused: false, hasUnstarted: true, link: 'restart-paused' }))}
      />,
    );
    const play = html.match(/<button[^>]*>Play<\/button>/)?.[0] ?? '';
    expect(play).not.toContain('disabled');
    expect(html).toContain('Paused by a backend restart — press Play');
  });

  it('Reconnecting has exactly one live status role', () => {
    const html = renderToStaticMarkup(
      <ComparisonPage source={sourceFor(stateWith({ link: 'reconnecting' }))} />,
    );
    expect((html.match(/role="status"/g) ?? []).length).toBe(1);
    expect(html).toContain('data-not-current="true"');
  });
});

describe('the live connection is in another window', () => {
  const elsewhere = () => ({
    ...sourceFor(stateWith({ link: 'elsewhere' })),
    continueHere: vi.fn(),
  });

  it('says so in words, offers to continue here and marks the values as not current', () => {
    const html = renderToStaticMarkup(<ComparisonPage source={elsewhere()} />);
    expect(html).toContain(
      'The live connection is in another window. Values here are not current.',
    );
    expect(html).toMatch(/<button[^>]*>Continue here<\/button>/);
    expect(html).toContain('data-not-current="true"');
    expect(html).toContain('These values are not current');
    expect((html.match(/role="status"/g) ?? []).length).toBe(1);
  });

  it('the shown state may be old, so Play and Pause are both left to the source', () => {
    for (const paused of [true, false]) {
      const source = { ...elsewhere(), getState: () => stateWith({ link: 'elsewhere', paused }) };
      const html = renderToStaticMarkup(<ComparisonPage source={source} />);
      for (const name of ['Play', 'Pause'])
        expect(html.match(new RegExp(`<button[^>]*>${name}</button>`))?.[0]).not.toContain(
          'disabled',
        );
    }
  });

  it('no other link offers to continue here', () => {
    for (const link of ['live', 'reconnecting', 'restart-paused', 'ended'] as const) {
      const source = { ...elsewhere(), getState: () => stateWith({ link }) };
      expect(renderToStaticMarkup(<ComparisonPage source={source} />)).not.toContain(
        'Continue here',
      );
    }
  });
});

describe('three times and the report on the live page', () => {
  const clock = new Date(2026, 11, 30, 17, 9, 21).getTime();
  const page = (overrides: Partial<SourceState>, extra: Partial<ComparisonSource> = {}) =>
    renderToStaticMarkup(
      <ComparisonPage source={{ ...sourceFor(stateWith(overrides)), ...extra }} />,
    );
  const codes = stateWith().vehicles.map((vehicle) => vehicle.vehicle.synthetic_code);
  const moving = (html: string, code: string) =>
    html.match(new RegExp(`data-row="moving" data-vehicle="${code}".*?</td>`))?.[0];

  it('virtual time, estimate and clock time each carry their name', () => {
    const html = page({
      lastMessageAt: clock,
      remainingMs: Object.fromEntries(codes.map((code, i) => [code, i === 1 ? null : 200_400])),
    });
    expect(html).toContain('t = 600 s · virtual time · 60x');
    expect(html).toMatch(/Last update 17:09:21, clock time<\/p>/);
    // the second vehicle has no estimate; for the third nothing is known at present
    expect(moving(html, codes[0])).toContain(
      'Estimate: about 201 s of download left, virtual time',
    );
    expect(moving(html, codes[1])).toContain('No time estimate');
    expect(moving(html, codes[1])).not.toContain('Estimate:');
  });

  it('an unknown throughput has no estimate either', () => {
    const html = page({ remainingMs: Object.fromEntries(codes.map((code) => [code, null])) });
    const unknown = codes
      .map((code) => moving(html, code)!)
      .filter((c) => c.includes('Unknown now'));
    expect(unknown).toHaveLength(1);
    expect(unknown[0]).toContain('No time estimate');
  });

  it('while values are not current the time says that they are from then', () => {
    for (const link of ['reconnecting', 'elsewhere'] as const)
      expect(page({ link, lastMessageAt: clock })).toContain(
        'Last update 17:09:21, clock time. The values are from then.',
      );
  });

  it('each vehicle has its own two buttons for the report', () => {
    const html = page({}, { saveReport: () => Promise.resolve([]) });
    for (const code of codes)
      for (const format of ['HTML', 'JSON'])
        expect(html).toContain(`${format}<span class="vh"> report of ${code}</span>`);
  });

  it('a source without them, like the recording, shows no clock time, estimate or export', () => {
    const html = page({});
    for (const word of ['Last update', 'clock time', 'Estimate:', 'Save the report'])
      expect(html).not.toContain(word);
  });
});
