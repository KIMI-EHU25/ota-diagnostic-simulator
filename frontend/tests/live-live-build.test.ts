import { describe, expect, it } from 'vitest';
import { build } from 'vite';

describe('the live build contains the live client and no recording', () => {
  it('built live output has the live words and the comparison endpoint, not recording data', async () => {
    const result = await build({
      configFile: new URL('../vite.live.config.ts', import.meta.url).pathname,
      logLevel: 'silent',
      build: { write: false, emptyOutDir: false },
    });
    const text = JSON.stringify(result);
    expect(text).toContain('Local live simulation, synthetic data');
    expect(text).toContain('comparisons/50');
    expect(text).not.toContain('ota-recording');
    expect(text).not.toContain('Recorded replay');
  });
});
