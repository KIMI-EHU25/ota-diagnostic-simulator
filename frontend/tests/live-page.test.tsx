import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { ComparisonPage } from '@/pages/ComparisonPage';
import { CommandResults } from '@/components/CommandResults';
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
    expect(html).not.toContain('t = 0 s');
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
