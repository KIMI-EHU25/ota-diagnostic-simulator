import { build, type Plugin } from 'vite';

/** One built file: its text and the source files that are in it. */
export interface BuiltFile {
  text: string;
  modules: readonly string[];
}
export type Built = Readonly<Record<string, BuiltFile>>;
export type Context = 'technician' | 'lab' | 'evaluation';
export const DOCUMENTS: Readonly<Record<Context, string>> = {
  technician: 'live.html',
  lab: 'lab.html',
  evaluation: 'evaluation.html',
};

/** Builds in memory; `plant` adds a line to one source file, to see a check turn red. */
export async function buildOf(config: string, plant?: { file: string; code: string }) {
  const plugin: Plugin = {
    name: 'plant',
    enforce: 'pre',
    transform: (code, id) =>
      plant !== undefined && id.endsWith(plant.file) ? `${code}\n${plant.code}` : undefined,
  };
  const result = await build({
    configFile: new URL(`../../${config}`, import.meta.url).pathname,
    logLevel: 'silent',
    plugins: [plugin],
    build: { write: false, emptyOutDir: false },
  });
  const files: Record<string, BuiltFile> = {};
  for (const one of Array.isArray(result) ? result : [result])
    for (const file of 'output' in one ? one.output : [])
      files[file.fileName] =
        file.type === 'chunk'
          ? {
              text: file.code,
              modules: Object.entries(file.modules)
                .filter(([, { renderedLength }]) => renderedLength > 0)
                .map(([id]) => id.split('/frontend/').at(-1)!),
            }
          : {
              text:
                typeof file.source === 'string'
                  ? file.source
                  : new TextDecoder().decode(file.source),
              modules: [],
            };
  return files as Built;
}

/**
 * Every file that a document can load: itself, each file whose name it mentions, and each that
 * those mention.  A piece that two documents share therefore counts for both, and a name in a
 * worker, a style sheet or a late import counts as well.
 */
export function loadedBy(files: Built, document: string): string[] {
  const found = new Set([document]);
  for (const name of found)
    for (const other of Object.keys(files))
      if (!other.endsWith('.html') && files[name].text.includes(other.split('/').at(-1)!))
        found.add(other);
  return [...found];
}

const word = (pattern: string): RegExp => new RegExp(`(?<![\\w-])(${pattern})(?![\\w-])`);
/** A whole text of the program, in any kind of quotes.  The libraries know a key `Delete`. */
const text = (pattern: string): RegExp => new RegExp(`(["'\`])(${pattern})\\1`);

/** What may not stand in any file that the document loads, whatever it is for. */
const FORBIDDEN: Readonly<Record<Context, readonly RegExp[]>> = {
  technician: [
    word('scenarios|scenario_\\w+'),
    word('ground[-_]truth'),
    /evaluation\.html/,
    /\/cancel\b/,
  ],
  lab: [word('ground[-_]truth'), word('diagnostics'), /\/findings\b/, /\/comparisons\b/],
  evaluation: [
    /\/(start|pause|resume|cancel|speed|comparisons)\b/,
    text('POST|post|PUT|put|PATCH|DELETE'),
    word('scenarios'),
    /\/(stream|diagnostics|findings)\b/,
  ],
};
/** Ways from one document to another that no document may have. */
const NOWHERE = [/serviceWorker/, /SharedWorker/, /indexedDB/];
/** The folders of the other contexts; `src/source/live/ask.ts` belongs to all. */
const FOREIGN: Readonly<Record<Context, RegExp>> = {
  technician: /^src\/(lab|evaluation)\//,
  lab: /^src\/(?!lab\/|frame\/|format\/|source\/live\/ask\.ts$|styles\.css$)/,
  evaluation: /^src\/(?!evaluation\/|frame\/|format\/|source\/live\/ask\.ts$|styles\.css$)/,
};

/** Everything in the built files that breaks the separation, as `document: file: what`. */
export function breaches(files: Built): string[] {
  const found: string[] = [];
  for (const context of Object.keys(DOCUMENTS) as Context[]) {
    const document = DOCUMENTS[context];
    if (!(document in files)) {
      found.push(`${document}: is missing`);
      continue;
    }
    for (const name of loadedBy(files, document)) {
      const { text: content, modules } = files[name];
      for (const pattern of [...FORBIDDEN[context], ...NOWHERE]) {
        const hit = pattern.exec(content);
        if (hit !== null) found.push(`${document}: ${name}: ${hit[0]}`);
      }
      for (const module of modules)
        if (FOREIGN[context].test(module)) found.push(`${document}: ${name}: ${module}`);
    }
  }
  return found;
}
