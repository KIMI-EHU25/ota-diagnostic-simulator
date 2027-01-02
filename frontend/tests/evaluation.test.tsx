import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import type { Report, Truth } from '@/evaluation/api';
import { compare } from '@/evaluation/compare';
import { Beside, EvaluationPage, readEvaluationAddress } from '@/evaluation/EvaluationPage';
import ended from './fixtures/lab/ended.json';

/** Truth and report of each preset, as the backend gave them. */
const of = (slug: keyof typeof ended) => {
  const { truth, report } = ended[slug] as unknown as { truth: Truth; report: Report };
  return { truth, report, said: compare(truth, report) };
};
const row = (slug: keyof typeof ended, index: number) => of(slug).said.rows[index];

describe('the truth beside the diagnosis', () => {
  it('healthy: both say the same, and nothing stays hidden', () => {
    expect(row('healthy', 0).truth).toEqual(['Completed at t = 1055 s']);
    expect(row('healthy', 0).engine).toEqual(['Completed, from the final report']);
    expect(row('healthy', 1)).toMatchObject({ truth: ['No fault'], engine: ['No finding'] });
    expect(of('healthy').said.unknowable).toEqual([]);
    expect(of('healthy').said.stages.every((one) => one.reported !== null)).toBe(true);
  });

  it('a stall: the fault, the finding 120 s later, and what the reports cannot show', () => {
    expect(row('actual_stall', 0).truth).toEqual(['Failed at t = 700 s, reason: Transfer timeout']);
    expect(row('actual_stall', 1).truth).toEqual([
      'The transfer stops. After 300 s the vehicle gives up: t = 400 s to t = 700 s',
    ]);
    expect(row('actual_stall', 1).engine).toEqual([
      'Download stalled: opened at t = 520 s, ended without recovery at t = 700 s, 120 s after the fault began',
    ]);
    expect(of('actual_stall').said.unknowable.join()).toContain('That the transfer itself stopped');
  });

  it('a display behind: recovered, 115 s after the fault began', () => {
    expect(row('stale_display', 1).truth).toEqual([
      'The owner display stays at 50 %: t = 400 s to t = 680 s',
    ]);
    expect(row('stale_display', 1).engine).toEqual([
      'Progress reporting mismatch: opened at t = 515 s, recovered at t = 695 s, 115 s after the fault began',
    ]);
  });

  it('silence: completed in truth, unconfirmed for the engine, and each unseen stage is named', () => {
    expect(row('missing_telemetry', 0)).toMatchObject({
      truth: ['Completed at t = 1055 s'],
      engine: ['Unconfirmed: no final report'],
    });
    expect(row('missing_telemetry', 2)).toMatchObject({
      truth: ['SYN-1.5.0'],
      engine: ['Not known; SYN-1.4.0 at t = 400 s was the last report'],
    });
    const { unknowable, stages } = of('missing_telemetry').said;
    expect(unknowable[0]).toBe(
      'How the update ended. It was completed at t = 1055 s, but the last report is from t = 400 s. Without a final report the engine names no outcome.',
    );
    expect(unknowable[1]).toBe(
      'Stages that no report named: Verifying, Ready to install, Installing, Post-install check, Completed.',
    );
    expect(stages.filter((one) => one.reported === null)).toHaveLength(5);
  });

  it('a session that was cancelled before the fault never came to it', () => {
    const { truth, report } = of('actual_stall');
    const early: Truth = {
      ...truth,
      internal_outcome: 'PENDING',
      failure_reason: null,
      transitions: truth.transitions.filter((one) => one.to_stage !== 'FAILED'),
    };
    const { content } = report;
    const said = compare(early, {
      content: {
        ...content,
        cutoff_sim_ms: 240_000,
        findings: [],
        session: { ...content.session, observed_outcome: 'UNCONFIRMED' },
      },
    });
    expect(said.rows[0].truth).toEqual([
      'The simulation was ended at t = 200 s, before the update came to an end',
    ]);
    expect(said.rows[1].truth[0]).toMatch(/It was not reached$/);
    expect(said.unknowable).toEqual([]);
  });

  it('a fault without words here is named and not passed over', () => {
    const { truth, report } = of('healthy');
    const faults = { ...truth.config.faults, verification_failure: true };
    expect(compare({ ...truth, config: { faults } }, report).rows[1].truth).toEqual([
      'Verification failure (not described here)',
    ]);
  });

  it('all of it stands on the page', () => {
    const { truth, report, said } = of('missing_telemetry');
    const html = renderToStaticMarkup(<Beside truth={truth} report={report} />);
    for (const line of [...said.rows.flatMap((one) => [...one.truth, ...one.engine])])
      expect(html).toContain(line);
    for (const line of said.unknowable) expect(html).toContain(line);
  });
});

describe('the address of the evaluation', () => {
  const ID = '11111111-1111-4111-8111-111111111111';
  it('is the ID of one session and nothing else', () => {
    expect(readEvaluationAddress(`?session=${ID}`)).toBe(ID);
    for (const search of ['', '?session=1', `?session=${ID}&token=x`, `?run=${ID}`]) {
      expect(readEvaluationAddress(search)).toBeNull();
      expect(renderToStaticMarkup(<EvaluationPage search={search} />)).toContain(
        'This is not an address of the evaluation',
      );
    }
  });
});
