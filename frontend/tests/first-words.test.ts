import { describe, expect, it } from 'vitest';
import { build } from 'vite';

describe('the first words of a page', () => {
  for (const [name, config, words] of [
    ['index.html', '../vite.config.ts', 'Loading the recorded comparison.'],
    ['live.html', '../vite.live.config.ts', 'Loading the live comparison.'],
    ['lab.html', '../vite.live.config.ts', 'Loading the lab.'],
    ['evaluation.html', '../vite.live.config.ts', 'Loading the evaluation.'],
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
      const page = files.find((file) => file.fileName === name);
      const html = page?.type === 'asset' ? String(page.source) : '';
      expect(html).toContain(words);
      expect(html.match(/rel="stylesheet"/g)).toHaveLength(1);
      expect(html.indexOf('rel="stylesheet"')).toBeGreaterThan(html.indexOf(words));
    });
  }
});
