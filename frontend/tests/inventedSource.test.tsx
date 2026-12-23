import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { ComparisonPage } from '@/pages/ComparisonPage';
import { createInventedSource } from './fixtures/inventedSource';

const NOTICE =
  'Interactive replay of recorded diagnostic engine output using synthetic vehicle data.';

function render(source: ReturnType<typeof createInventedSource>): string {
  return renderToStaticMarkup(<ComparisonPage source={source} />);
}

describe('the same page is driven by a second, invented source', () => {
  it('uses the invented codes and shows only controls its capabilites support', () => {
    const source = createInventedSource();
    const html = render(source);
    expect(html).toContain(NOTICE);
    expect(html).toContain('INV-A1');
    expect(html).toContain('INV-B2');
    expect(html).toContain('INV-C3');
    expect(html).toContain('No report yet');
    expect(html).not.toContain('SYN-VEH-');
    expect(html).not.toContain('0 s</button>');
    expect(html).not.toContain('400 s</button>');
    expect(html).not.toContain('aria-label="Playback speed"');
    expect(html).not.toContain('Replay from start');
    expect(html).toContain('Change order');
  });

  it('releases one report per play and keeps the page data-driven', () => {
    const source = createInventedSource();
    expect(source.reportCount()).toBe(0);
    for (let index = 1; index <= 3; index += 1) {
      source.play();
      expect(source.reportCount()).toBe(index);
      const html = render(source);
      expect(html).toContain('INV-A1');
    }
    // The fourth report carries an unseen finding code, whose wording is looked up by code.
    source.play();
    expect(source.reportCount()).toBe(4);
    const withFinding = render(source);
    expect(withFinding).toContain('Invented observation');
    expect(withFinding).toContain('Rule met: made-up threshold: value &gt; 5.');
    expect(withFinding).toContain('Medium severity, since t = 20 s');
    expect(withFinding).toContain('INV-B2');
  });

  it('keeps the page on screen through an interruption and recovers on retry', () => {
    const source = createInventedSource();
    source.play();
    source.play();
    const before = render(source);
    expect(before).toContain('INV-A1');
    expect(before).not.toContain('The invented feed was interrupted.');

    source.interrupt();
    expect(source.getState().status).toBe('error');
    const interrupted = render(source);
    expect(interrupted).toContain('role="alert"');
    expect(interrupted).toContain('The invented feed was interrupted.');
    expect(interrupted).toContain('Try again');
    expect(interrupted).toContain('INV-A1');
    expect(interrupted).toContain('INV-B2');
    expect(interrupted).toContain('INV-C3');
    expect(interrupted).toContain(NOTICE);
    expect(source.reportCount()).toBe(2);

    source.retry();
    expect(source.getState().status).toBe('ready');
    const recovered = render(source);
    expect(recovered).not.toContain('The invented feed was interrupted.');
    expect(recovered).toContain('INV-A1');
    source.play();
    expect(source.reportCount()).toBe(3);
    expect(render(source)).toContain('INV-C3');
  });
});
