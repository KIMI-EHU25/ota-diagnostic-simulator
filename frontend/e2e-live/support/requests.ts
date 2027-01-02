import http from 'node:http';
import type { AddressInfo } from 'node:net';
import type { Browser, BrowserContext, BrowserContextOptions, Request } from '@playwright/test';
import { LIVE } from './live';

/**
 * Who may ask the server for what.  This is the only place of the list; every browser test of
 * the three documents uses it.
 */
export type Context = 'technician' | 'lab' | 'evaluation';

const ID = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}';
/** `GET /sessions/ID?limit&cursor`: the path below /api/v1 and the parameters it may have. */
const rule = (line: string) => {
  const [method, rest] = line.split(' ');
  const [path, query = ''] = rest.split('?');
  return {
    method,
    path: new RegExp(`^/api/v1${path.replace('ID', `(${ID})`)}$`),
    query: query.split('&').filter(Boolean),
    ofComparison: method !== 'GET' && path.includes('ID'),
  };
};
const ALLOWED: Readonly<Record<Context, readonly ReturnType<typeof rule>[]>> = {
  technician: [
    'GET /overview',
    'GET /sessions?limit&cursor',
    'GET /sessions/ID/diagnostics',
    'GET /sessions/ID/events?limit&after_event_id',
    'GET /sessions/ID/stream?numbering&after',
    'GET /sessions/ID/report?format',
    'POST /comparisons/50',
    // Only for the sessions of a comparison.
    'POST /sessions/ID/(start|pause|resume)',
    'PATCH /sessions/ID/speed',
  ].map(rule),
  lab: [
    'GET /scenarios?limit&cursor',
    'GET /scenarios/ID',
    'GET /vehicles?limit&cursor',
    'GET /vehicles/ID',
    'GET /sessions?limit&cursor',
    'GET /sessions/ID',
    'POST /vehicles',
    'POST /sessions',
    'POST /sessions/ID/(start|pause|resume|cancel)',
    'PATCH /sessions/ID/speed',
  ].map(rule),
  evaluation: [
    'GET /sessions/ID',
    'GET /sessions/ID/report?format=json',
    'GET /sessions/ID/ground-truth',
  ].map(rule),
};

/** The addresses that a document may have; everything else in one could be a hint. */
const ADDRESSES: Readonly<Record<string, RegExp>> = {
  '/': /^$/,
  '/live.html': new RegExp(
    `^$|^\\?view=history(&cursor=[\\w%.~-]+)?$|^\\?run=${ID}(,${ID}){2}$|^\\?session=${ID}(&run=${ID}(,${ID}){2})?$`,
  ),
  '/lab.html': new RegExp(`^$|^\\?session=${ID}$|^\\?launch=SYN-[0-9A-Z]{10}$`),
  '/evaluation.html': new RegExp(`^\\?session=${ID}$|^$`),
};
export const isAddress = ({ pathname, search, hash }: URL): boolean =>
  hash === '' && (ADDRESSES[pathname]?.test(search) ?? false);

export interface Asked {
  method: string;
  url: string;
  /** The document that asked; null when the browser does not say, for a shared worker. */
  by: Context | null;
}

/** A header that only the browser of a test has; it never reaches the server. */
const MARK = 'x-test-asked-by';

const CONTEXTS: Readonly<Record<string, Context>> = {
  '/live.html': 'technician',
  '/lab.html': 'lab',
  '/evaluation.html': 'evaluation',
};

/** Why this request is not allowed, or null. */
export function refusal(
  { method, url, by }: Asked,
  comparison: ReadonlySet<string>,
): string | null {
  const at = new URL(url);
  const line = `${by ?? 'somebody'}: ${method} ${at.pathname}${at.search}`;
  if (at.origin !== new URL(LIVE).origin) return `${by ?? 'somebody'}: ${method} ${url}`;
  if (!at.pathname.startsWith('/api/')) {
    const file = /^\/(assets\/[\w.-]+\.(js|css)|favicon\.ico)$/.test(at.pathname);
    return method === 'GET' && (isAddress(at) || (file && at.search === '')) ? null : line;
  }
  if (by === null) return line;
  const names = [...at.searchParams].map(([name, value]) => [name, `${name}=${value}`]);
  const fits = ALLOWED[by].some((one) => {
    const id = one.path.exec(at.pathname);
    return (
      id !== null &&
      one.method === method &&
      names.every((name) => name.some((text) => one.query.includes(text))) &&
      one.query.every((want) => !want.includes('=') || names.some((name) => name[1] === want)) &&
      (by !== 'technician' || !one.ofComparison || comparison.has(id[1]))
    );
  });
  return fits ? null : line;
}

export interface Watched {
  context: BrowserContext;
  /** Everything that was asked so far, by whatever means. */
  asked(): Asked[];
  /** What of it is not in the list. */
  refused(): string[];
  /**
   * The next such request (`POST sessions`) gets no usable answer: the connection breaks
   * before the server has seen it, or after the server has done it.
   */
  lose(line: string, when: 'before' | 'after'): void;
  close(): Promise<void>;
}

/**
 * A browser window whose whole traffic goes through a proxy of the test.  The proxy sees what
 * the page itself cannot hide: streams, downloads, beacons and every kind of worker.
 *
 * Which document asked is said by the events of the browser and, for a `fetch`, by a mark on the
 * request itself, which the proxy takes off.  The events alone are not enough: they come after the
 * request, and when a page is left at that very moment there is none at all.  A request without
 * both belongs to nobody, and then it is refused.
 */
export async function watched(
  browser: Browser,
  options: BrowserContextOptions = {},
): Promise<Watched> {
  const wire: Asked[] = [];
  const told: Asked[] = [];
  const comparison = new Set<string>();
  const losing: { line: string; when: 'before' | 'after' }[] = [];
  /** A head and no body.  Without the head the browser would send the request again by itself. */
  const breakOff = (response: http.ServerResponse): void => {
    response.writeHead(200, { 'content-type': 'application/json', 'content-length': '1000' });
    response.write('{', () => response.destroy());
  };
  /** The sessions of the comparison that a document has in its address. */
  const remember = ({ pathname, searchParams }: URL): void => {
    const run = pathname === '/live.html' ? searchParams.get('run') : null;
    for (const id of run?.split(',') ?? []) comparison.add(id);
  };
  const proxy = http.createServer((request, response) => {
    const url = request.url!;
    const mark = request.headers[MARK];
    delete request.headers[MARK];
    const from = typeof mark === 'string' ? new URL(mark, LIVE) : null;
    if (from !== null) remember(from);
    wire.push({ method: request.method!, url, by: CONTEXTS[from?.pathname ?? ''] ?? null });
    const line = `${request.method} ${new URL(url).pathname.split('/').at(-1)}`;
    const index = losing.findIndex((one) => one.line === line);
    const lost = index < 0 ? null : losing.splice(index, 1)[0].when;
    if (lost === 'before') {
      breakOff(response);
      return;
    }
    const passed = http.request(
      url,
      { method: request.method, headers: request.headers },
      (answer) => {
        if (lost === 'after') {
          answer.on('end', () => breakOff(response)).resume();
          return;
        }
        response.writeHead(answer.statusCode!, answer.headers);
        response.flushHeaders();
        if (url.endsWith('/comparisons/50')) {
          const parts: Buffer[] = [];
          answer.on('data', (part: Buffer) => parts.push(part));
          answer.on('end', () => {
            for (const id of Buffer.concat(parts).toString().matchAll(new RegExp(ID, 'g')))
              comparison.add(id[0]);
          });
        }
        answer.on('close', () => answer.complete || response.destroy());
        answer.pipe(response);
      },
    );
    passed.on('error', () => response.destroy());
    response.on('close', () => passed.destroy());
    request.pipe(passed);
  });
  // An encrypted connection or a web socket; neither belongs to this page.
  proxy.on('connect', (request, socket) => {
    wire.push({ method: 'CONNECT', url: `https://${request.url}/`, by: null });
    socket.end('HTTP/1.1 403 Forbidden\r\n\r\n');
  });
  await new Promise<void>((done) => proxy.listen(0, '127.0.0.1', done));
  const { port } = proxy.address() as AddressInfo;
  const context = await browser.newContext({
    ...options,
    proxy: { server: `http://127.0.0.1:${port}` },
  });
  await context.addInitScript((name) => {
    const real = window.fetch.bind(window);
    window.fetch = (input, init) => {
      const request = new Request(input, init);
      // Another host would be asked for its permission first, and that is another request.
      if (new URL(request.url).origin === location.origin)
        request.headers.set(name, `${location.pathname}${location.search}`);
      return real(request);
    };
  }, MARK);
  const documentOf = (request: Request): URL | null => {
    try {
      return new URL(request.frame().url());
    } catch {
      return null;
    }
  };
  context.on('request', (request) => {
    if (!/^https?:/.test(request.url())) return;
    const document = documentOf(request);
    if (document !== null) remember(document);
    told.push({
      method: request.method(),
      url: request.url(),
      by: CONTEXTS[document?.pathname ?? ''] ?? null,
    });
  });
  const asked = (): Asked[] => {
    const rest = told.map(({ method, url }) => `${method} ${url}`);
    const untold = wire.filter(({ method, url }) => {
      const index = rest.indexOf(`${method} ${url}`);
      if (index >= 0) rest.splice(index, 1);
      return index < 0;
    });
    return [...told, ...untold];
  };
  return {
    context,
    asked,
    refused: () =>
      asked()
        .map((one) => refusal(one, comparison))
        .filter((one) => one !== null),
    lose: (line, when) => void losing.push({ line, when }),
    close: async () => {
      await context.close();
      proxy.closeAllConnections();
      await new Promise((done) => proxy.close(done));
    },
  };
}
