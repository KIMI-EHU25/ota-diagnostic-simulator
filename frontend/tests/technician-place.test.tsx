import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { LiveApp } from '@/live-main';
import { LabPage } from '@/lab/LabPage';
import { EvaluationPage } from '@/evaluation/EvaluationPage';
import { readRunAddress } from '@/pages/live-runs';
import { TechnicianHead } from '@/pages/TechnicianHead';
import { Offline } from '@/frame';

const ID = '11111111-1111-4111-8111-111111111111';
const links = (html: string) =>
  [...html.matchAll(/<a href="([^"]*)"([^>]*)>([^<]*)<\/a>/g)].map(
    ([, to, more, text]) =>
      `${text}: ${to}${more.includes('aria-current="page"') ? ' (here)' : ''}`,
  );

describe('the addresses of the technician', () => {
  it('knows the history and one of its pages', () => {
    expect(readRunAddress('?view=history')).toEqual({ kind: 'history', cursor: null });
    expect(readRunAddress('?view=history&cursor=abc')).toEqual({ kind: 'history', cursor: 'abc' });
  });

  it.each([
    '?view=',
    '?view=lab',
    '?view=history&view=history',
    `?view=history&session=${ID}`,
    `?view=history&run=${ID}`,
    '?cursor=abc',
    `?session=${ID}&cursor=abc`,
    `?session=${ID}&preset=A`,
    '?preset=A',
  ])('%s is no address', (search) => {
    expect(readRunAddress(search)).toEqual({ kind: 'invalid' });
  });
});

describe('every page has the same head', () => {
  it('the technician: overview, history, lab, and the present one is marked', () => {
    expect(links(renderToStaticMarkup(<LiveApp initialSearch="" />))).toEqual([
      'Overview: live.html (here)',
      'History: live.html?view=history',
      'Lab: lab.html',
    ]);
    expect(links(renderToStaticMarkup(<LiveApp initialSearch="?view=history" />))).toEqual([
      'Overview: live.html',
      'History: live.html?view=history (here)',
      'Lab: lab.html',
    ]);
    expect(links(renderToStaticMarkup(<TechnicianHead />))).toHaveLength(3);
  });

  it('lab and evaluation: the overview, and no way from one to the other', () => {
    for (const page of [
      <LabPage key="lab" search="" />,
      <EvaluationPage key="evaluation" search={`?session=${ID}`} />,
    ]) {
      const html = renderToStaticMarkup(page);
      expect(links(html)).toEqual(['Overview: live.html']);
      expect(html).toContain('Local live simulation, synthetic data');
      expect(html).toContain('It does not monitor a vehicle.');
      expect(html).toContain('Loading the ');
    }
  });

  it('no connection is said as an error, with a way to try again', () => {
    const html = renderToStaticMarkup(<Offline onRetry={() => undefined} />);
    expect(html).toContain('role="alert"');
    expect(html).toContain('No connection to the backend');
    expect(html).toContain('Try again');
  });
});
