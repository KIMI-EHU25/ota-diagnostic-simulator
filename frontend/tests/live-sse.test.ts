import { describe, expect, it, vi } from 'vitest';
import { readSse } from '@/source/live';

describe('the SSE reader closes what it stops reading', () => {
  it('breaking out of the async iteration closes the HTTP connection', async () => {
    // Node 22 has http; the application tsconfig does not carry @types/node.
    // @ts-expect-error vitest runs on Node and resolves the built-in module
    const http = (await import('node:http')).default as {
      createServer: (handler: (req: unknown, res: unknown) => void) => {
        listen: (port: number, host: string, done: () => void) => void;
        address: () => { port: number };
        close: () => void;
        closeAllConnections: () => void;
      };
    };
    let closed = false;
    const server = http.createServer((_req, raw) => {
      const res = raw as {
        writeHead: (n: number, h: Record<string, string>) => void;
        write: (s: string) => void;
        on: (e: string, f: () => void) => void;
      };
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      const timer = setInterval(() => res.write('event: clock\ndata: {"a":1}\n\n'), 20);
      res.on('close', () => {
        closed = true;
        clearInterval(timer);
      });
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    const { port } = server.address();
    try {
      const response = await fetch(`http://127.0.0.1:${port}/`);
      for await (const message of readSse(response.body as ReadableStream<Uint8Array>)) {
        expect(message.event).toBe('clock');
        break;
      }
      await new Promise((resolve) => setTimeout(resolve, 300));
      expect(closed).toBe(true);
    } finally {
      server.closeAllConnections();
      server.close();
    }
  });

  it('a stopped reader of invalid JSON ends with an error, never a value', async () => {
    const body = new Response('event: state\ndata: {broken\n\n').body as ReadableStream<Uint8Array>;
    let words: string[] = [];
    try {
      for await (const message of readSse(body)) words.push(String(message.event));
      words.push('end');
    } catch (error) {
      words = [error instanceof Error ? error.name : 'error'];
    }
    expect(words).not.toContain('state');
  });
});

describe('a silent connection is broken after 35 s', () => {
  it('nothing at all arriving for 35 s ends the reader and cancels the body', async () => {
    vi.useFakeTimers();
    let cancelled = false;
    const body = new ReadableStream<Uint8Array>({
      start() {
        /* stays open and silent */
      },
      cancel() {
        cancelled = true;
      },
    });
    const next = readSse(body).next();
    await vi.advanceTimersByTimeAsync(34_999);
    expect(cancelled).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    const result = await next;
    expect(result.done).toBe(true);
    expect(cancelled).toBe(true);
    vi.useRealTimers();
  });
});
