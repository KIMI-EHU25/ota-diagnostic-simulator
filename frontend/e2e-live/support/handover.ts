import type { BrowserContext, Page } from '@playwright/test';
import { API } from './live';
import { isAddress } from './requests';

/**
 * From the lab to the technician goes the ID of the session and nothing else.  This looks at
 * every way in which one document of a browser can leave something for the next one.
 */
const TITLES: Readonly<Record<string, string>> = {
  '/live.html': 'OTA Diagnostic Simulator — live comparison',
  '/lab.html': 'OTA Diagnostic Simulator — lab',
  '/evaluation.html': 'OTA Diagnostic Simulator — evaluation',
};

export interface Handover {
  /**
   * Call it in the document that was reached: what came over beside the ID, as `way: what`.
   * The address is that of the vehicle, if no other one is given.
   */
  look(page: Page, id: string, address?: string): Promise<string[]>;
}

/** Call it before the first page of the context is opened. */
export async function watchHandover(context: BrowserContext): Promise<Handover> {
  const said: string[] = [];
  await context.exposeBinding('handedOver', (_source, way: string, what: string) => {
    said.push(`${way}: ${what}`);
  });
  // What leaves no trace is written down when it happens.
  await context.addInitScript(() => {
    const { handedOver } = window as unknown as { handedOver(way: string, what: string): void };
    const tell = (way: string, what: unknown): void => {
      let text = String(what);
      try {
        text = JSON.stringify(what) ?? text;
      } catch {
        // It stays as it is.
      }
      handedOver(way, text);
    };
    const before = (owner: object, name: string, way: string): void => {
      const all = owner as Record<string, (...given: unknown[]) => unknown>;
      const real = all[name];
      all[name] = function (this: unknown, ...given) {
        tell(way, given);
        return real.apply(this, given);
      };
    };
    before(BroadcastChannel.prototype, 'postMessage', 'broadcast');
    before(Storage.prototype, 'setItem', 'storage written');
    if ('serviceWorker' in navigator)
      before(ServiceWorkerContainer.prototype, 'register', 'service worker');
    window.SharedWorker = new Proxy(window.SharedWorker, {
      construct(real, given: [string]) {
        tell('shared worker', given);
        return new real(...given);
      },
    });
    window.addEventListener('message', (event) => tell('message', event.data), true);
    window.addEventListener('storage', (event) => tell('storage event', event.newValue), true);
  });

  async function look(
    page: Page,
    id: string,
    address = `/live.html?session=${id}`,
  ): Promise<string[]> {
    const found: string[] = [];
    const wrong = (way: string, what: unknown): void => {
      found.push(`${way}: ${typeof what === 'string' ? what : JSON.stringify(what)}`);
    };
    const url = new URL(page.url());
    if (`${url.pathname}${url.search}${url.hash}` !== address) wrong('address', page.url());
    const left = await page.evaluate(async () => {
      const files: string[] = [];
      const directory = (await navigator.storage.getDirectory()) as unknown as {
        keys(): AsyncIterable<string>;
      };
      for await (const name of directory.keys()) files.push(name);
      const { navigation } = window as unknown as {
        navigation: { currentEntry: { getState(): unknown }; entries(): { url: string | null }[] };
      };
      const locks = await navigator.locks.query();
      return {
        empty: {
          referrer: document.referrer,
          'window.name': window.name,
          opener: window.opener === null ? '' : 'the window before is still there',
          cookie: document.cookie,
          localStorage: JSON.stringify(Object.entries(localStorage)),
          sessionStorage: JSON.stringify(Object.entries(sessionStorage)),
          'history.state': JSON.stringify(history.state ?? {}),
          'navigation state': JSON.stringify(navigation.currentEntry.getState() ?? {}),
          IndexedDB: JSON.stringify((await indexedDB.databases()).map(({ name }) => name)),
          caches: JSON.stringify(await caches.keys()),
          files: JSON.stringify(files),
          'service worker': JSON.stringify(
            (await navigator.serviceWorker.getRegistrations()).map(({ scope }) => scope),
          ),
          locks: JSON.stringify(
            [...(locks.held ?? []), ...(locks.pending ?? [])]
              .map(({ name }) => name)
              .filter((name) => !/^ota-live-(turn|streams)$/.test(name ?? '')),
          ),
        },
        entries: navigation.entries().map((entry) => entry.url),
      };
    });
    for (const [way, what] of Object.entries(left.empty))
      if (!['', '[]', '{}'].includes(what)) wrong(way, what);
    // The browser hides the address of a page that sends no referrer; Back shows it below.
    for (const entry of left.entries) if (entry !== null) judge('history', entry, id, wrong);
    const title = await page.title();
    if (title !== TITLES['/live.html']) wrong('title', title);
    if (page.workers().length > 0)
      wrong(
        'worker',
        page.workers().map((one) => one.url()),
      );
    for (const cookie of await page.context().cookies()) wrong('cookie', cookie.name);
    const { synthetic_code: code } = (await (await fetch(`${API}/sessions/${id}`)).json()) as {
      synthetic_code: string;
    };
    if (!/^SYN-[0-9A-Z]{10}$/.test(code)) wrong('vehicle code', code);

    // What Back brings, and then forward again to the same page.
    if ((await page.goBack()) !== null || page.url() !== url.href) {
      if (page.url() !== 'about:blank') {
        judge('back', page.url(), id, wrong);
        const back = await page.title();
        if (back !== TITLES[new URL(page.url()).pathname]) wrong('back: title', back);
        const states = await page.evaluate(() => {
          const { navigation } = window as unknown as {
            navigation: { currentEntry: { getState(): unknown } };
          };
          return [history.state, navigation.currentEntry.getState()].map((one) =>
            JSON.stringify(one ?? {}),
          );
        });
        if (states[0] !== '{}') wrong('back: history.state', states[0]);
        if (states[1] !== '{}') wrong('back: navigation state', states[1]);
      }
      await page.goForward();
    }
    return [...found, ...said];
  }
  return { look };
}

/** An address of the three documents that names no other session and starts nothing. */
function judge(
  way: string,
  address: string,
  id: string,
  wrong: (way: string, what: string) => void,
): void {
  const url = new URL(address);
  const session = url.searchParams.get('session');
  if (!isAddress(url) || url.searchParams.has('launch') || (session ?? id) !== id)
    wrong(way, address);
}
