import { describe, expect, it } from 'vitest';
import { build } from 'vite';

describe('the first words of a page', () => {
  for (const [name, config, words] of [
    ['published', '../vite.config.ts', 'Loading the recorded comparison.'],
    ['live', '../vite.live.config.ts', 'Loading the live comparison.'],
  ]) {
    it(`${name}: they stand in the HTML file, and the style sheet that would hold them back comes after them`, async () => {
      const result = await build({
        configFile: new URL(config, import.meta.url).pathname,
        logLevel: 'silent',
        build: { write: false, emptyOutDir: false },
      });
      const files = (Array.isArray(result) ? result : [result]).flatMap((item) =>
        'output' in item ? item.output : [],
      );
      const page = files.find((file) => file.fileName.endsWith('.html'));
      const html = page?.type === 'asset' ? String(page.source) : '';
      expect(html).toContain(words);
      expect(html.match(/rel="stylesheet"/g)).toHaveLength(1);
      expect(html.indexOf('rel="stylesheet"')).toBeGreaterThan(html.indexOf(words));
    });
  }
});
