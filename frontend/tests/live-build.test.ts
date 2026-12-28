import { describe, expect, it } from 'vitest';
import { build } from 'vite';

describe('the published build does not contain the live client yet', () => {
  it('no built JavaScript, HTML or CSS mentions the live API prefix', async () => {
    const result = await build({
      configFile: new URL('../vite.config.ts', import.meta.url).pathname,
      logLevel: 'silent',
      build: { write: false, emptyOutDir: false },
    });
    const outputs = Array.isArray(result) ? result : [result];
    const text = JSON.stringify(outputs);
    expect(text).not.toContain('/api/v1');
    expect(text).not.toContain('LIVE_API_PREFIX');
    const built = outputs.flatMap((item) => ('output' in item ? item.output : []));
    const code = built
      .filter((item) => item.type === 'chunk')
      .map((item) => item.code)
      .join('\n');
    expect(code.length).toBeGreaterThan(10_000);
  });
});
