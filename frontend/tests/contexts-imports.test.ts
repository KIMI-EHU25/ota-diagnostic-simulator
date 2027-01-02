import { ESLint } from 'eslint';
import { describe, expect, it } from 'vitest';

/** The import rules between the technician, the lab and the evaluation, each broken once. */
const root = decodeURIComponent(new URL('../src/', import.meta.url).pathname);
const eslint = new ESLint({ cwd: root.replace(/src\/$/, '') });

async function refusals(file: string, code: string): Promise<string[]> {
  const [result] = await eslint.lintText(code, { filePath: `${root}${file}` });
  return result.messages
    .filter(({ ruleId }) => ruleId === 'architecture/boundaries')
    .map(({ messageId }) => messageId!);
}
const use = (from: string) => `import { x } from '${from}';\nexport const y = x;\n`;

describe('a document imports only its own files and what all of them share', () => {
  it.each([
    ['lab/a.ts', '@/pages/live-runs'],
    ['lab/a.ts', '@/source/live'],
    ['lab/a.ts', '@/source/live/client'],
    ['lab/a.ts', '../components/StatusIcon'],
    ['lab/a.ts', '@/contracts'],
    ['lab/a.ts', '@/diagnosis'],
    ['lab/a.ts', '/src/live-main.tsx'],
    ['lab/a.ts', '@/technician.css'],
    ['lab/a.ts', '@/evaluation/main'],
    ['evaluation/a.ts', '@/lab/main'],
    ['evaluation/a.ts', '@/diagnosis'],
    ['evaluation/a.ts', '../source/words'],
    ['pages/a.ts', '@/lab/LabPage'],
    ['pages/a.ts', '@/evaluation/EvaluationPage'],
    ['source/live/a.ts', '../../lab/LabPage'],
    ['live-main.tsx', './lab/LabPage'],
    ['main.tsx', './evaluation/EvaluationPage'],
    ['frame/a.ts', '@/lab/LabPage'],
    ['frame/a.ts', '@/pages/live-runs'],
    ['frame/a.ts', '@/contracts'],
    ['source/live/ask.ts', './client'],
    ['source/live/ask.ts', '@/source/types'],
  ])('%s does not import %s', async (file, from) => {
    expect(await refusals(file, use(from))).toEqual(['context']);
  });

  it.each([
    ['a type', "export type X = import('@/evaluation/a').X;", 'context'],
    ['a type import', "import type { X } from '@/evaluation/a';\nexport type Y = X;", 'context'],
    ['a second name', "export * from '@/evaluation/a';", 'context'],
    ['a late import', "export const x = () => import('@/evaluation/a');", 'context'],
    ['a name put together', 'export const x = (n: string) => import(`@/${n}/a`);', 'hidden'],
    ['a file address', "export const x = new URL('../evaluation/a', import.meta.url);", 'hidden'],
    ['a list of files', "export const x = import.meta.glob('../evaluation/*');", 'hidden'],
  ])('not by %s either', async (_name, code, messageId) => {
    expect(await refusals('lab/a.ts', code)).toEqual([messageId]);
  });

  it.each([
    ['lab/a.ts', '@/format'],
    ['lab/a.ts', '@/frame'],
    ['lab/a.ts', './b'],
    ['lab/a.ts', '@/source/live/ask'],
    ['evaluation/a.ts', '@/source/live/ask'],
    ['pages/a.ts', '@/frame'],
    ['frame/a.ts', '@/format'],
  ])('%s may import %s', async (file, from) => {
    expect(await refusals(file, use(from))).toEqual([]);
  });

  it('the style sheets keep to the same border', async () => {
    // The names of Node are unknown to the types of this project, which are those of a browser.
    const fs = (await import('node:fs' as string)) as {
      readdirSync(from: string, how: { recursive: true }): string[];
      readFileSync(from: string, how: 'utf8'): string;
    };
    const sheets = fs.readdirSync(root, { recursive: true }).filter((one) => /\.css$/.test(one));
    const loads = Object.fromEntries(
      sheets.map((sheet) => [
        sheet,
        [
          ...fs
            .readFileSync(`${root}${sheet}`, 'utf8')
            .matchAll(/@import\s+(?:url\()?['"]?([^'")\s;]+)/g),
        ].map(([, to]) => to),
      ]),
    );
    expect(loads).toEqual({
      'styles.css': [],
      'vehicle.css': [],
      'sessions.css': [],
      'frame/frame.css': [],
      'technician.css': ['./styles.css', './frame/frame.css', './vehicle.css', './sessions.css'],
      'lab/lab.css': ['../styles.css', '../frame/frame.css'],
      'evaluation/evaluation.css': ['../styles.css', '../frame/frame.css'],
    });
  });
});
