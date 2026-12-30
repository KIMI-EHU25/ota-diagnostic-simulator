/**
 * The recorded adapter: loads part 1 at the t = 600 s barrier, reveals only data
 * at or before the current position, and asks for part 2 only after playback
 * passes t = 600 s. Part 2 is released again when playback goes back.
 */

import type { RecordingPart } from '@/contracts';
import { PlaybackClock, clampPosition } from '@/playback';
import type { SourceState, ComparisonSource, SourceCapabilities } from '@/source/types';
import { RECORDED_WORDS } from '@/source/words';
import { projectRecording } from './project';

const BARRIER_MS = 600_000;
const CHECKPOINT_400_MS = 400_000;
/** Not one more byte of a part for this long: the connection is dead. */
const SILENT_MS = 30_000;

const CAPABILITIES: SourceCapabilities = {
  seek: true,
  speeds: [10, 30, 60],
  restart: true,
  checkpoints: [
    { id: 'start', label: '0 s', positionMs: 0 },
    { id: 't400', label: '400 s', positionMs: CHECKPOINT_400_MS },
    { id: 'barrier', label: '600 s', positionMs: BARRIER_MS },
    { id: 'end', label: 'End', positionMs: null },
  ],
};

type PendingIntent =
  { kind: 'play' } | { kind: 'seek'; positionMs: number } | { kind: 'end' } | null;

export interface RecordedSourceOptions {
  /** Directory containing part-1.json / part-2.json; defaults to ./recording/. */
  baseUrl?: string;
  fetchImpl?: typeof fetch;
  clock?: PlaybackClock;
}

function isRecordingPart(value: unknown, expectedPart: 1 | 2): value is RecordingPart {
  if (typeof value !== 'object' || value === null) return false;
  const candidate = value as Record<string, unknown>;
  return (
    candidate.format === 'ota-recording/2' &&
    candidate.part === expectedPart &&
    typeof candidate.from_t === 'number' &&
    typeof candidate.to_t === 'number' &&
    typeof candidate.t0_sim_ms === 'number' &&
    Array.isArray(candidate.vehicles) &&
    Array.isArray(candidate.texts) &&
    Array.isArray(candidate.findings) &&
    Array.isArray(candidate.reports) &&
    Array.isArray(candidate.steps) &&
    Array.isArray(candidate.events)
  );
}

/** The whole text of an answer; `heard` is called for every piece that arrives. */
async function readText(response: Response, heard: () => void): Promise<string> {
  if (response.body === null) return response.text();
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let text = '';
  for (;;) {
    const { value, done } = await reader.read();
    heard();
    text += decoder.decode(value, { stream: !done });
    if (done) return text;
  }
}

function defaultBaseUrl(): string {
  return new URL('recording/', document.baseURI).href;
}

export function createRecordedSource(options: RecordedSourceOptions = {}): ComparisonSource {
  const fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
  const baseUrl = options.baseUrl ?? defaultBaseUrl();
  const barrierMs = BARRIER_MS;

  let part1: RecordingPart | null = null;
  let part2: RecordingPart | undefined;
  let part2Promise: Promise<void> | null = null;
  let initialPromise: Promise<void> | null = null;
  let closed = false;

  let status: SourceState['status'] = 'loading';
  let error: string | null = null;
  let positionMs = 0;
  let paused = true;
  let ended = false;
  let speed = 60;
  let pendingIntent: PendingIntent = null;

  const listeners = new Set<() => void>();

  const endMs = (): number | null => (part2?.end ? part2.end.t * 1000 : null);

  let state: SourceState = {
    status: 'loading',
    error: null,
    positionMs: 0,
    vehiclePositionMs: {},
    link: 'none',
    timeOriginSimMs: 0,
    paused: true,
    ended: false,
    speed,
    axisMaxMs: barrierMs,
    vehicles: [],
    capabilities: CAPABILITIES,
    provenance: null,
    words: RECORDED_WORDS,
  };

  function setStateAndNotify(): void {
    if (closed) return;
    const projection = part1 ? projectRecording(part1, part2, positionMs) : null;
    state = {
      status,
      error,
      positionMs: clampPosition(positionMs, 0, projection?.axisMaxMs ?? barrierMs),
      vehiclePositionMs: Object.fromEntries(
        (projection?.vehicles ?? []).map((vehicle) => [
          vehicle.vehicle.synthetic_code,
          clampPosition(positionMs, 0, projection?.axisMaxMs ?? barrierMs),
        ]),
      ),
      link: 'none',
      timeOriginSimMs: part1?.t0_sim_ms ?? 0,
      paused,
      ended: projection?.ended ?? false,
      speed,
      axisMaxMs: projection?.axisMaxMs ?? barrierMs,
      vehicles: projection?.vehicles ?? [],
      capabilities: CAPABILITIES,
      words: RECORDED_WORDS,
      provenance: part1
        ? {
            policyVersion: part1.policy_version,
            policyHash: part1.policy_hash,
            engineVersion: part1.engine_version,
          }
        : null,
    };
    for (const listener of [...listeners]) listener();
  }

  const clock = options.clock ?? new PlaybackClock({ onDelta: (delta) => onClockDelta(delta) });

  function applyIntent(intent: PendingIntent): void {
    if (!part1) return;
    const end = endMs();
    if (intent?.kind === 'seek') {
      positionMs = clampPosition(intent.positionMs, 0, end ?? barrierMs);
      paused = true;
      ended = end !== null && positionMs >= end;
      status = 'ready';
      error = null;
      setStateAndNotify();
      return;
    }
    if (intent?.kind === 'end') {
      positionMs = end ?? barrierMs;
      paused = true;
      ended = end !== null && positionMs >= end;
      status = 'ready';
      error = null;
      setStateAndNotify();
      return;
    }
    if (intent?.kind === 'play') {
      if (end !== null && positionMs >= end) {
        ended = true;
        paused = true;
        setStateAndNotify();
        return;
      }
      status = 'ready';
      error = null;
      paused = false;
      clock.start(speed);
      setStateAndNotify();
      return;
    }
    status = 'ready';
    error = null;
    setStateAndNotify();
  }

  function onClockDelta(deltaMs: number): void {
    if (!part1 || closed || paused) return;
    const barrier = part1.to_t * 1000;
    const next = positionMs + deltaMs;
    if (!part2) {
      // A tick may land exactly on the barrier (50 ms ticks at 60x/30x/10x do).
      // Playback the user started must continue through that point by requesting
      // part 2; it may never stop by itself. Resting at 600 s is a different state
      // and still requests nothing.
      if (next >= barrier) {
        positionMs = barrier;
        paused = true;
        clock.pause();
        pendingIntent = { kind: 'play' };
        void loadPart2();
        return;
      }
      positionMs = next;
      setStateAndNotify();
      return;
    }
    const last = endMs();
    if (last !== null && next >= last) {
      positionMs = last;
      paused = true;
      ended = true;
      clock.pause();
      setStateAndNotify();
      return;
    }
    positionMs = next;
    setStateAndNotify();
  }

  async function fetchPart(part: 1 | 2): Promise<RecordingPart> {
    const url = new URL(`part-${part}.json`, baseUrl).href;
    // A dead connection may never end by itself.  A slow one is left alone while it brings bytes.
    const silent = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const heard = (): void => {
      clearTimeout(timer);
      timer = setTimeout(() => silent.abort(), SILENT_MS);
    };
    heard();
    try {
      const response = await fetchImpl(url, {
        headers: { Accept: 'application/json' },
        signal: silent.signal,
      });
      if (!response.ok) throw new Error('recording request failed');
      const body: unknown = JSON.parse(await readText(response, heard));
      if (!isRecordingPart(body, part)) throw new Error('recording has an unexpected shape');
      return body;
    } finally {
      clearTimeout(timer);
    }
  }

  async function loadInitial(): Promise<void> {
    if (initialPromise) return initialPromise;
    status = 'loading';
    error = null;
    paused = true;
    setStateAndNotify();
    initialPromise = (async () => {
      try {
        const loaded = await fetchPart(1);
        part1 = loaded;
        positionMs = barrierMs;
        paused = true;
        ended = false;
        status = 'ready';
        setStateAndNotify();
      } catch {
        status = 'error';
        error = 'The recorded comparison could not be loaded.';
        paused = true;
        setStateAndNotify();
      } finally {
        initialPromise = null;
      }
    })();
    return initialPromise;
  }

  async function loadPart2(): Promise<void> {
    if (part2) return;
    if (part2Promise) return part2Promise;
    status = 'loading';
    error = null;
    paused = true;
    setStateAndNotify();
    part2Promise = (async () => {
      try {
        const loaded = await fetchPart(2);
        part2 = loaded;
        status = 'ready';
        error = null;
        const intent = pendingIntent;
        pendingIntent = null;
        applyIntent(intent);
      } catch {
        status = 'error';
        error = 'The rest of the recording could not be loaded.';
        paused = true;
        setStateAndNotify();
      } finally {
        part2Promise = null;
      }
    })();
    return part2Promise;
  }

  function requestPart2(intent: PendingIntent): void {
    pendingIntent = intent;
    void loadPart2();
  }

  function play(): void {
    if (!part1 || status === 'loading' || status === 'error' || ended) return;
    if (!part2 && positionMs >= barrierMs) {
      pendingIntent = { kind: 'play' };
      void loadPart2();
      return;
    }
    if (paused) {
      paused = false;
      clock.start(speed);
      setStateAndNotify();
    }
  }

  function pause(): void {
    if (status === 'loading' && !part1) return;
    if (pendingIntent?.kind === 'play') pendingIntent = null;
    clock.pause();
    if (status === 'error') return;
    paused = true;
    setStateAndNotify();
  }

  function seek(targetMs: number): void {
    if (!part1 || part2Promise || initialPromise) return;
    const barrier = part1.to_t * 1000;
    const target = Math.max(0, targetMs);
    clock.pause();
    pendingIntent = null;
    paused = true;
    if (target > barrier && !part2) {
      requestPart2({ kind: 'seek', positionMs: target });
      return;
    }
    if (target <= barrier) {
      // Going back hides everything after the barrier again.
      part2 = undefined;
    }
    const end = endMs();
    positionMs = clampPosition(target, 0, end ?? barrier);
    ended = end !== null && positionMs >= end;
    status = 'ready';
    error = null;
    setStateAndNotify();
  }

  function seekToEnd(): void {
    if (!part1 || part2Promise || initialPromise) return;
    clock.pause();
    pendingIntent = null;
    paused = true;
    if (!part2) {
      requestPart2({ kind: 'end' });
      return;
    }
    positionMs = endMs() ?? part1.to_t * 1000;
    paused = true;
    ended = true;
    status = 'ready';
    error = null;
    setStateAndNotify();
  }

  function setSpeed(multiplier: number): void {
    if (!CAPABILITIES.speeds.includes(multiplier)) return;
    speed = multiplier;
    clock.setSpeed(multiplier);
    setStateAndNotify();
  }

  function restart(): void {
    if (!part1) return;
    clock.pause();
    part2 = undefined;
    pendingIntent = null;
    positionMs = 0;
    paused = true;
    ended = false;
    status = 'ready';
    error = null;
    setStateAndNotify();
  }

  function retry(): void {
    if (status !== 'error') return;
    error = null;
    if (!part1) {
      void loadInitial();
      return;
    }
    status = 'loading';
    paused = true;
    setStateAndNotify();
    if (part2) {
      status = 'ready';
      setStateAndNotify();
      return;
    }
    void loadPart2();
  }

  function dispose(): void {
    closed = true;
    clock.pause();
    listeners.clear();
  }

  // Begin with part 1 only. The page opens at the t = 600 s barrier, paused.
  void loadInitial();

  return {
    subscribe(listener: () => void): () => void {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    getState: () => state,
    play,
    pause,
    seek,
    seekToEnd,
    setSpeed,
    restart,
    retry,
    dispose,
  };
}

export { BARRIER_MS, CHECKPOINT_400_MS };
