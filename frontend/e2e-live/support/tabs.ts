import { spawn, type ChildProcess } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { chromium } from '@playwright/test';
import { sleep } from './live';

/**
 * Tabs of one browser window, driven without Playwright.  Playwright keeps every page
 * visible; here the browser itself hides a tab when another one is shown, and the page gets
 * the real `visibilitychange`.
 */
interface Answer {
  id?: number;
  sessionId?: string;
  method?: string;
  params?: { requestId: string; request?: { url: string } };
  result?: Record<string, unknown>;
  error?: { message: string };
}

export class Tab {
  constructor(
    private readonly tabs: Tabs,
    readonly targetId: string,
    readonly sessionId: string,
  ) {}

  /** The value of an expression in the page. */
  async read<T>(expression: string): Promise<T> {
    const answer = await this.tabs.send(
      'Runtime.evaluate',
      { expression, returnByValue: true, awaitPromise: true, userGesture: true },
      this.sessionId,
    );
    if (answer.exceptionDetails !== undefined)
      throw new Error(JSON.stringify(answer.exceptionDetails));
    return (answer.result as { value: T }).value;
  }

  async until(expression: string, ms: number): Promise<void> {
    const end = Date.now() + ms;
    while (!(await this.read<boolean>(`Boolean(${expression})`))) {
      if (Date.now() > end)
        throw new Error(`After ${ms} ms not: ${expression}\n${await this.text('main')}`);
      await sleep(50);
    }
  }

  text(selector: string): Promise<string> {
    return this.read(`document.querySelector(${JSON.stringify(selector)})?.innerText ?? ''`);
  }

  async press(name: string): Promise<void> {
    const button = `[...document.querySelectorAll('button')].find((b) => b.innerText.trim() === ${JSON.stringify(name)} && !b.disabled)`;
    await this.until(button, 12_000);
    await this.read(`${button}.click()`);
  }

  show(): Promise<unknown> {
    return this.tabs.send('Target.activateTarget', { targetId: this.targetId });
  }
}

export class Tabs {
  /** Event streams that are open now, in all tabs together, and the most there ever were. */
  readonly streams = { open: new Set<string>(), most: 0 };
  private readonly waiting = new Map<number, (answer: Answer) => void>();
  private last = 0;

  private constructor(
    private readonly browser: ChildProcess,
    private readonly profile: string,
    private readonly socket: WebSocket,
  ) {
    socket.onmessage = (message) => this.hear(JSON.parse(String(message.data)) as Answer);
  }

  static async start(): Promise<Tabs> {
    const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'ota-tabs-'));
    const browser = spawn(
      chromium.executablePath(),
      [
        '--headless',
        '--remote-debugging-port=0',
        `--user-data-dir=${profile}`,
        '--no-first-run',
        '--no-sandbox',
        '--use-mock-keychain',
        '--password-store=basic',
        'about:blank',
      ],
      { stdio: ['ignore', 'ignore', 'pipe'] },
    );
    try {
      const address = await new Promise<string>((resolve, reject) => {
        let said = '';
        browser.stderr.on('data', (data) => {
          said += String(data);
          const found = said.match(/ws:\/\/\S+/);
          if (found !== null) resolve(found[0]);
        });
        browser.on('exit', () => reject(new Error(`The browser ended: ${said}`)));
        setTimeout(() => reject(new Error(`The browser gave no address: ${said}`)), 15_000);
      });
      const socket = new WebSocket(address);
      await new Promise((resolve, reject) => {
        socket.onopen = resolve;
        socket.onerror = reject;
      });
      return new Tabs(browser, profile, socket);
    } catch (error) {
      browser.kill('SIGKILL');
      fs.rmSync(profile, { recursive: true, force: true });
      throw error;
    }
  }

  private hear(answer: Answer): void {
    if (answer.id !== undefined) {
      this.waiting.get(answer.id)?.(answer);
      this.waiting.delete(answer.id);
      return;
    }
    const { open } = this.streams;
    const key = `${answer.sessionId} ${answer.params?.requestId}`;
    if (answer.method === 'Network.requestWillBeSent') {
      if (new URL(answer.params!.request!.url).pathname.endsWith('/stream')) open.add(key);
      this.streams.most = Math.max(this.streams.most, open.size);
    } else if (/^Network\.loading(Finished|Failed)$/.test(answer.method ?? '')) {
      open.delete(key);
    }
  }

  async send(
    method: string,
    params: Record<string, unknown> = {},
    sessionId?: string,
  ): Promise<Record<string, unknown>> {
    const id = (this.last += 1);
    const answer = await new Promise<Answer>((resolve) => {
      this.waiting.set(id, resolve);
      this.socket.send(JSON.stringify({ id, method, params, sessionId }));
    });
    if (answer.error !== undefined) throw new Error(`${method}: ${answer.error.message}`);
    return answer.result ?? {};
  }

  /** A new tab in front of the others, or behind them; `before` runs before the page does. */
  async open(
    url: string,
    { background = false, before = '' }: { background?: boolean; before?: string } = {},
  ): Promise<Tab> {
    const { targetId } = await this.send('Target.createTarget', { url: 'about:blank', background });
    const { sessionId } = await this.send('Target.attachToTarget', { targetId, flatten: true });
    const tab = new Tab(this, String(targetId), String(sessionId));
    await this.send('Network.enable', {}, tab.sessionId);
    await this.send('Page.enable', {}, tab.sessionId);
    await this.send('Page.addScriptToEvaluateOnNewDocument', { source: before }, tab.sessionId);
    await this.send('Page.navigate', { url }, tab.sessionId);
    return tab;
  }

  async close(): Promise<void> {
    const ended = new Promise((resolve) => this.browser.once('exit', resolve));
    void this.send('Browser.close').catch(() => undefined);
    const timer = setTimeout(() => this.browser.kill('SIGKILL'), 3_000);
    if (this.browser.exitCode === null && this.browser.signalCode === null) await ended;
    clearTimeout(timer);
    this.socket.close();
    fs.rmSync(this.profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
}

/**
 * Runs before the page: `received[session]` has every event that came over a stream or a
 * page of events, and `asked[session]` the position after which each stream was opened.
 */
export const RECORD_EVENTS = `(() => {
  const real = window.fetch.bind(window);
  window.received = {};
  window.asked = {};
  window.fetch = async (input, init) => {
    const response = await real(input, init);
    const url = new URL(String(input), location.href);
    const [, id, what] = url.pathname.match(/sessions\\/([^/]+)\\/(stream|events)$/) ?? [];
    if (what === undefined || response.status !== 200) return response;
    const events = (window.received[id] ??= []);
    if (what === 'events') {
      events.push(...(await response.clone().json()).items);
      return response;
    }
    (window.asked[id] ??= []).push(Number(url.searchParams.get('after')));
    const [mine, theirs] = response.body.tee();
    void (async () => {
      let rest = '';
      for await (const text of mine.pipeThrough(new TextDecoderStream())) {
        const blocks = (rest + text).split(/\\r?\\n\\r?\\n/);
        rest = blocks.pop();
        for (const block of blocks)
          if (/^event: ?session_event$/m.test(block))
            events.push(JSON.parse(block.match(/^data: ?(.*)$/m)[1]));
      }
    })().catch(() => undefined);
    return new Response(theirs, { status: 200, headers: response.headers });
  };
})()`;
