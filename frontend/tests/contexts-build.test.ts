import { beforeAll, describe, expect, it } from 'vitest';
import { breaches, buildOf, DOCUMENTS, loadedBy, type Built } from './support/contexts';

/** The built files of the technician, the lab and the evaluation keep apart. */
const LIVE = 'vite.live.config.ts';
const without = (files: string[]) =>
  files.map((one) => one.replace(/-[\w-]{8}\.(js|css)/, '.$1')).sort();

describe('the three documents of the live build', () => {
  let files: Built = {};
  beforeAll(async () => {
    files = await buildOf(LIVE);
  });

  it('no file that a document loads has anything of another one', () => {
    expect(breaches(files)).toEqual([]);
  });

  it('each document has its own start file, and the shared piece counts for all three', () => {
    expect(without(loadedBy(files, DOCUMENTS.technician))).toEqual([
      'assets/frame.js',
      'assets/live.css',
      'assets/live.js',
      'live.html',
    ]);
    for (const name of ['lab', 'evaluation'] as const) {
      const loaded = without(loadedBy(files, DOCUMENTS[name]));
      expect(loaded).toContain(`assets/${name}.js`);
      expect(loaded).toContain('assets/frame.js');
      expect(loaded).not.toContain('assets/live.js');
    }
  });

  it('the program of each document is really looked at', () => {
    const modules = Object.values(DOCUMENTS).map((one) =>
      loadedBy(files, one).flatMap((name) => files[name].modules),
    );
    expect(modules[0]).toContain('src/pages/VehiclePage.tsx');
    expect(modules[1]).toContain('src/lab/LabPage.tsx');
    expect(modules[2]).toContain('src/evaluation/EvaluationPage.tsx');
    for (const one of modules) expect(one).toContain('src/frame/Head.tsx');
  });

  it('lab and evaluation send no address to the next page', () => {
    const referrer = '<meta name="referrer" content="no-referrer" />';
    expect(files[DOCUMENTS.lab].text).toContain(referrer);
    expect(files[DOCUMENTS.evaluation].text).toContain(referrer);
  });
});

describe('each breach turns the check red', () => {
  const api = (path: string, method = 'GET') =>
    `void fetch(\`/api/v1${path}\`, { method: '${method}' });`;
  it.each([
    ['technician asks for scenarios', 'src/live-main.tsx', api('/scenarios'), ['live']],
    ['technician asks for the truth', 'src/live-main.tsx', api('/x/ground-truth'), ['live']],
    [
      'technician links to the evaluation',
      'src/live-main.tsx',
      "location.assign('evaluation.html');",
      ['live'],
    ],
    [
      'technician has code of the lab',
      'src/live-main.tsx',
      "import { LabPage } from '@/lab/LabPage';\nconsole.log(LabPage);",
      ['live'],
    ],
    [
      'technician loads code of the lab late',
      'src/live-main.tsx',
      "void import('@/lab/LabPage').then(console.log);",
      ['live'],
    ],
    ['lab asks for the truth', 'src/lab/main.tsx', api('/x/ground-truth'), ['lab']],
    ['lab asks for the diagnosis', 'src/lab/main.tsx', api('/x/diagnostics'), ['lab']],
    ['lab asks for findings', 'src/lab/main.tsx', api('/x/findings'), ['lab']],
    [
      'lab has code of the technician',
      'src/lab/main.tsx',
      "import { readRunAddress } from '@/pages/live-runs';\nconsole.log(readRunAddress);",
      ['lab'],
    ],
    ['evaluation starts', 'src/evaluation/main.tsx', api('/x/start'), ['evaluation']],
    ['evaluation sends', 'src/evaluation/main.tsx', api('/x', 'POST'), ['evaluation']],
    [
      'the shared piece knows the truth: red for everybody who loads it',
      'src/frame/Head.tsx',
      "export const truth = '/ground-truth';\nconsole.log(truth);",
      ['live', 'lab'],
    ],
    [
      'the shared piece sends a command: red for the evaluation',
      'src/frame/Head.tsx',
      api('/x/pause', 'POST'),
      ['evaluation'],
    ],
    ['a worker for all windows', 'src/lab/main.tsx', "new SharedWorker('/assets/x.js');", ['lab']],
    [
      'a service worker',
      'src/live-main.tsx',
      "void navigator.serviceWorker.register('/x.js');",
      ['live'],
    ],
    ['a database', 'src/lab/main.tsx', "indexedDB.open('x');", ['lab']],
  ])('%s', async (_name, file, code, red) => {
    const found = breaches(await buildOf(LIVE, { file, code }));
    expect([...new Set(found.map((one) => one.split('.')[0]))]).toEqual(red);
  });

  it('a document that is not built', async () => {
    const files = { ...(await buildOf(LIVE)) } as Record<string, Built[string]>;
    delete files['lab.html'];
    expect(breaches(files)).toEqual(['lab.html: is missing']);
  });
});

describe('the published recorded page', () => {
  it('has nothing of the frame, the lab or the evaluation', async () => {
    const files = await buildOf('vite.config.ts');
    const modules = Object.values(files).flatMap((one) => one.modules);
    expect(modules).toContain('src/pages/ComparisonPage.tsx');
    expect(modules.filter((one) => /^src\/(frame|lab|evaluation)\//.test(one))).toEqual([]);
    const text = Object.values(files)
      .map((one) => one.text)
      .join('\n');
    expect(text).not.toMatch(/(live|lab|evaluation)\.html|head-links|createContext\(null\)/);
  });
});
