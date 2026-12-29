/**
 * A small SSE reader for the live source.  It turns bytes into the same
 * `{event, id, data}` blocks the recorded fixtures contain; validation stays in
 * the client, before any value can be used.
 */

export interface SseMessage {
  event: string | undefined;
  id: string | undefined;
  data: unknown;
}

export function parseSseBlock(lines: readonly string[]): SseMessage | null {
  const fields: Record<string, string> = {};
  for (const line of lines) {
    const at = line.indexOf(':');
    if (at <= 0) continue;
    fields[line.slice(0, at)] = line.slice(at + 1).replace(/^ /, '');
  }
  if (fields['event'] === undefined || fields['data'] === undefined) return null;
  return {
    event: fields['event'],
    id: fields['id'],
    data: JSON.parse(fields['data']) as unknown,
  };
}

/** Nothing at all for 35 s means the connection is broken (section 6.2). */
export const IDLE_BREAK_MS = 35_000;

export async function* readSse(
  body: ReadableStream<Uint8Array>,
  idleMs = IDLE_BREAK_MS,
): AsyncGenerator<SseMessage> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let rest = '';
  let idle: ReturnType<typeof setTimeout> | undefined;
  const arm = (): void => {
    if (idle !== undefined) clearTimeout(idle);
    idle = setTimeout(() => {
      void reader.cancel();
    }, idleMs);
  };
  arm();
  try {
    for (;;) {
      const { value, done } = await reader.read();
      arm();
      rest += decoder.decode(value, { stream: !done });
      const blocks = rest.split(/\r?\n\r?\n/);
      rest = blocks.pop() ?? '';
      for (const block of blocks) {
        const message = parseSseBlock(block.split(/\r?\n/));
        if (message !== null && message.event !== undefined && message.event !== 'retry')
          yield message;
      }
      if (done) return;
    }
  } finally {
    if (idle !== undefined) clearTimeout(idle);
    // A caller that stops reading must close the HTTP connection; releaseLock alone
    // leaves the request open and a browser has only six connections.
    await reader.cancel();
    reader.releaseLock();
  }
}
