import { useEffect, useMemo, useState, useSyncExternalStore } from 'react';
import type { ComparisonSource } from '@/source';
import { assessVehicle } from '@/diagnosis';
import { MatrixTable, type VehicleEntry } from '@/components/MatrixTable';
import { TransportDock } from '@/components/TransportDock';
import { formatAt } from '@/format';
import { buildHeadline } from './headline';

type Theme = 'light' | 'dark';

function initialTheme(): Theme {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return 'light';
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function permutationsOf(count: number): number[][] {
  if (count <= 0) return [[]];
  if (count > 5) return [Array.from({ length: count }, (_, index) => index)];
  const result: number[][] = [];
  const build = (prefix: number[], remaining: number[]) => {
    if (remaining.length === 0) {
      result.push(prefix);
      return;
    }
    for (let index = 0; index < remaining.length; index += 1) {
      build(
        [...prefix, remaining[index]],
        remaining.filter((_, other) => other !== index),
      );
    }
  };
  build(
    [],
    Array.from({ length: count }, (_, index) => index),
  );
  return result;
}

export function ComparisonPage({ source }: { source: ComparisonSource }) {
  const state = useSyncExternalStore(source.subscribe, source.getState, source.getState);
  const [theme, setTheme] = useState<Theme>(initialTheme);
  const [orderIndex, setOrderIndex] = useState(0);
  const [rulesOpen, setRulesOpen] = useState(false);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const media = window.matchMedia('(prefers-color-scheme: dark)');
    const listener = (event: MediaQueryListEvent) => setTheme(event.matches ? 'dark' : 'light');
    media.addEventListener('change', listener);
    return () => media.removeEventListener('change', listener);
  }, []);

  const hasData = state.vehicles.length > 0;
  const positionSimMs = state.timeOriginSimMs + state.positionMs;

  const allEntries = useMemo<VehicleEntry[]>(
    () =>
      state.vehicles.map((vehicle) => ({
        vehicle,
        assessment: assessVehicle(vehicle, positionSimMs, state.timeOriginSimMs),
      })),
    [state.vehicles, positionSimMs, state.timeOriginSimMs],
  );

  const permutations = useMemo(() => permutationsOf(allEntries.length), [allEntries.length]);
  const currentOrder = permutations[orderIndex % permutations.length] ?? [];
  const entries = currentOrder
    .map((index) => allEntries[index])
    .filter((entry): entry is VehicleEntry => entry !== undefined);
  const orderLabel =
    permutations.length > 1
      ? `${(orderIndex % permutations.length) + 1} of ${permutations.length}`
      : null;
  const headline = buildHeadline(entries, state.ended);
  const resultSimMs = allEntries[0]?.vehicle.result?.sim_ms ?? null;
  const playback = state.ended ? 'ended' : state.paused ? 'paused' : 'playing';

  const actions = {
    play: () => source.play(),
    pause: () => source.pause(),
    seek: (positionMs: number) => source.seek(positionMs),
    seekToEnd: () => source.seekToEnd(),
    setSpeed: (multiplier: number) => source.setSpeed(multiplier),
    restart: () => source.restart(),
    changeOrder: () => setOrderIndex((value) => (value + 1) % Math.max(1, permutations.length)),
  };

  return (
    <div className="app-shell">
      <a className="skip-link" href="#comparison">
        Skip to the comparison
      </a>
      <div className="site-header">
        <header className="topbar">
          <div className="topbar-inner">
            <div className="brand">
              <span>OTA Diagnostic Simulator</span>
              <span className="recorded-mark">Recorded replay</span>
            </div>
            <button
              type="button"
              className="theme-toggle"
              onClick={() => setTheme((value) => (value === 'light' ? 'dark' : 'light'))}
              aria-label={theme === 'light' ? 'Switch to dark theme' : 'Switch to light theme'}
            >
              {theme === 'light' ? 'Dark theme' : 'Light theme'}
            </button>
          </div>
        </header>
        <p className="data-notice">
          Interactive replay of recorded diagnostic engine output using synthetic vehicle data.
        </p>
      </div>

      <main
        id="comparison"
        tabIndex={-1}
        data-source-status={state.status}
        data-playback={playback}
      >
        {!hasData && state.status === 'loading' && (
          <section className="state-panel" role="status" aria-live="polite">
            <h1>Loading the recorded comparison…</h1>
            <p>The recorded engine output is being read from this page only.</p>
          </section>
        )}

        {!hasData && state.status === 'error' && (
          <section className="state-panel" role="alert">
            <h1>The comparison could not be loaded</h1>
            <p>{state.error ?? 'The recorded comparison is unavailable.'}</p>
            <button type="button" className="btn btn-primary" onClick={() => source.retry()}>
              Try again
            </button>
          </section>
        )}

        {!hasData && state.status === 'ready' && (
          <section className="state-panel" role="status">
            <h1>No vehicles in this recording</h1>
            <p>There is no recorded comparison to show.</p>
            <button type="button" className="btn" onClick={() => source.retry()}>
              Try again
            </button>
          </section>
        )}

        {hasData && (
          <>
            {state.status === 'error' && (
              <div className="banner banner-error" role="alert">
                <div>
                  <b>{state.error ?? 'The recording could not continue.'}</b>
                  <p>The table below still shows the last state already received.</p>
                </div>
                <button type="button" className="btn" onClick={() => source.retry()}>
                  Try again
                </button>
              </div>
            )}
            {state.status === 'loading' && (
              <div className="banner banner-loading" role="status">
                <span>Loading the rest of the recording…</span>
                <span>Still showing {formatAt(positionSimMs, state.timeOriginSimMs)}.</span>
              </div>
            )}
            <div className="page-head">
              <h1>{headline.title}</h1>
              <p className="sub">
                {headline.subtitle}
                {resultSimMs !== null && (
                  <> Engine result at {formatAt(resultSimMs, state.timeOriginSimMs)}.</>
                )}
              </p>
            </div>
            <MatrixTable
              entries={entries}
              positionMs={state.positionMs}
              axisMaxMs={state.axisMaxMs}
              t0SimMs={state.timeOriginSimMs}
              rulesOpen={rulesOpen}
              onToggleRules={() => setRulesOpen((value) => !value)}
              provenance={state.provenance}
            />
            <TransportDock
              state={state}
              actions={actions}
              canChangeOrder={permutations.length > 1}
              orderLabel={orderLabel}
            />
          </>
        )}
      </main>
    </div>
  );
}
