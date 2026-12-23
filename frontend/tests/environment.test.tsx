import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

// Scaffold check for the jsdom-free unit test environment. The comparison page
// tests replace or extend this file.
describe('unit test environment', () => {
  it('runs in Node without a DOM shim', () => {
    expect(typeof window).toBe('undefined');
    expect(typeof document).toBe('undefined');
  });

  it('renders React markup with react-dom/server', () => {
    expect(renderToStaticMarkup(<p>recorded replay</p>)).toBe('<p>recorded replay</p>');
  });
});
