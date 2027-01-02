import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { neutralCode, readLabAddress } from '@/lab/address';
import type { Scenario } from '@/lab/api';
import { whyNot } from '@/lab/Control';
import { PreviewPanel } from '@/lab/Form';
import { checkInputs } from '@/lab/inputs';
import { LabPage } from '@/lab/LabPage';
import { clockTime, presetsOf, previewOf } from '@/lab/preview';
import { fieldErrors, refusalWords } from '@/lab/words';
import ended from './fixtures/lab/ended.json';
import listed from './fixtures/lab/scenarios.json';

const scenarios = listed as unknown as Scenario[];
const ID = '11111111-1111-4111-8111-111111111111';
const refused = (code: string, details: Record<string, unknown> = {}, status = 422) =>
  ({ kind: 'refused', status, code, message: 'In the words of the server.', details }) as const;

describe('the addresses of the lab', () => {
  it('knows three', () => {
    expect(readLabAddress('')).toEqual({ kind: 'form' });
    expect(readLabAddress(`?session=${ID}`)).toEqual({ kind: 'control', id: ID });
    expect(readLabAddress('?launch=SYN-0A1B2C3D4E')).toEqual({
      kind: 'launch',
      code: 'SYN-0A1B2C3D4E',
    });
  });
  it.each([
    '?session=1',
    `?session=${ID}&launch=SYN-0A1B2C3D4E`,
    `?session=${ID}&session=${ID}`,
    '?launch=SYN-STALL',
    '?launch=SYN-0a1b2c3d4e',
    '?preset=A',
  ])('%s is none, and says so in one sentence', (search) => {
    expect(readLabAddress(search)).toEqual({ kind: 'invalid' });
    expect(renderToStaticMarkup(<LabPage search={search} />)).toContain(
      'This is not an address of the lab',
    );
  });
  it('a code says nothing and is a new one each time', () => {
    const codes = Array.from({ length: 2_000 }, neutralCode);
    expect(codes.filter((code) => !/^SYN-[0-9A-Z]{10}$/.test(code))).toEqual([]);
    expect(new Set(codes).size).toBe(2_000);
    expect(new Set(codes.join('').replaceAll('SYN-', '')).size).toBe(36);
  });
});

describe('the presets', () => {
  it('are the four core ones in their order, with the recovery as an option of the fourth', () => {
    const presets = presetsOf(scenarios);
    expect(presets.map(({ name }) => name)).toEqual([
      'Healthy',
      'A Actual transfer stall',
      'B Stale progress display',
      'C Missing telemetry',
    ]);
    expect(presets.map(({ recovery }) => recovery?.slug ?? null)).toEqual([
      null,
      null,
      null,
      'missing_telemetry_recovery',
    ]);
  });

  it.each(Object.entries(ended))('%s: the preview is what the engine then does', (slug, one) => {
    const { steps, before, end, incomplete } = previewOf(
      scenarios.find((scenario) => scenario.slug === slug)!.config,
    );
    expect(incomplete).toBe(false);
    const { transitions, config } = one.truth;
    const start = transitions.find(({ to_stage }) => to_stage === 'DOWNLOADING')!.sim_ms;
    const last = transitions.at(-1)!;
    expect(before).toBe(start);
    expect(end).toBe(last.sim_ms - start);
    const ending = steps.find(({ kind }) => kind === 'end')!;
    expect(ending.text).toContain(last.to_stage === 'FAILED' ? 'fails' : 'complete');
    // Each stage of the engine after the download begins where a stretch of the preview begins.
    const begins = steps.map(({ from }) => from + start);
    for (const { sim_ms } of transitions.filter((it) => it.sim_ms >= start))
      expect(begins).toContain(sim_ms);
    const faults = steps.filter(({ kind }) => kind === 'fault');
    expect(faults).toHaveLength(slug === 'healthy' ? 0 : 1);
    const silence = config.faults.telemetry_suppression;
    if (silence !== null)
      expect([faults[0].from, faults[0].to]).toEqual([
        silence.after_download_ms,
        silence.resume_at_download_ms ?? end,
      ]);
  });

  it('a setting without words is not passed over', () => {
    const { config } = scenarios[0];
    const faults = { ...config.faults, verification_failure: true };
    const preview = previewOf({ ...config, faults });
    expect(preview.incomplete).toBe(true);
    expect(renderToStaticMarkup(<PreviewPanel preview={preview} speed={60} />)).toContain(
      'settings that the preview does not describe',
    );
  });

  it('the time on the clock follows the speed', () => {
    const preview = previewOf(scenarios.find(({ slug }) => slug === 'healthy')!.config);
    expect(clockTime(preview, 1)).toBe('about 18 minutes');
    expect(clockTime(preview, 60)).toBe('about 18 s');
    expect(clockTime(preview, 'instant')).toBe('as fast as this computer can');
  });
});

describe('the inputs', () => {
  const good = { seed: '42', target: 'SYN-1.5.0', vehicleId: null };
  it('good ones have no error', () => {
    for (const seed of ['0', '42', '2147483647'])
      expect(checkInputs({ ...good, seed }, 'SYN-1.4.0')).toEqual({});
  });
  it.each(['', '-1', '1.5', 'abc', '1e3', '2147483648'])('the seed %j is refused', (seed) => {
    expect(Object.keys(checkInputs({ ...good, seed }, 'SYN-1.4.0'))).toEqual(['seed']);
  });
  it.each(['', ' ', 'a b', '-x', 'x'.repeat(65), 'SYN-1.4.0', 'é'])(
    'the version %j is refused',
    (target) => {
      expect(Object.keys(checkInputs({ ...good, target }, 'SYN-1.4.0'))).toEqual(['target']);
    },
  );
});

describe('a refusal of the server in words', () => {
  it('names the limits with their numbers and what can be done', () => {
    const live = refusalWords(
      refused('LIMIT_EXCEEDED', { limit: 'live_sessions', limit_value: 10 }, 429),
    );
    expect(live).toMatch(/^10 sessions are running.*Pause or cancel one/);
    const stored = refusalWords(
      refused('LIMIT_EXCEEDED', { limit: 'stored_sessions', limit_value: 1000 }, 429),
    );
    expect(stored).toMatch(/^1,000 sessions are stored.*OTA_MAX_SESSIONS/);
  });
  it('names the field', () => {
    const answer = refused('VALIDATION_ERROR', {
      errors: [{ location: 'body.target_version', reason: 'same_as_starting_version' }],
    });
    expect(Object.keys(fieldErrors(answer))).toEqual(['body.target_version']);
    expect(refusalWords(answer)).toBe(
      'The target version is the version that the vehicle has already.',
    );
  });
  it('and otherwise uses the words of the server', () => {
    expect(refusalWords(refused('SOMETHING_NEW'))).toBe('In the words of the server.');
  });
});

describe('which command is possible', () => {
  it('follows the state table of the backend, and every other one has a reason', () => {
    const possible = (state: Parameters<typeof whyNot>[1]) =>
      (['start', 'pause', 'resume', 'cancel', 'speed'] as const).filter(
        (action) => whyNot(action, state) === null,
      );
    expect(possible('CREATED')).toEqual(['start', 'cancel', 'speed']);
    expect(possible('RUNNING')).toEqual(['pause', 'cancel', 'speed']);
    expect(possible('OPERATOR_PAUSED')).toEqual(['resume', 'cancel', 'speed']);
    expect(possible('RESTART_PAUSED')).toEqual(['resume', 'cancel', 'speed']);
    expect(possible('FINISHED')).toEqual([]);
    expect(possible('CANCELLED')).toEqual([]);
  });
});
