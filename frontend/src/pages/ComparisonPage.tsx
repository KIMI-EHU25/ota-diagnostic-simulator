import { useEffect, useMemo, useState, useSyncExternalStore, type ReactNode } from 'react';
import type { CommandResult, ComparisonSource, ReportFormat, SharedStop } from '@/source';
import { assessVehicle } from '@/diagnosis';
import { MatrixTable, type VehicleEntry } from '@/components/MatrixTable';
import { TransportDock } from '@/components/TransportDock';
import { CommandResults } from '@/components/CommandResults';
import { formatAt, formatClock } from '@/format';
import { buildHeadline } from './headline';
import { commandResultOf, repeatCommand } from './commands';
import { TechnicianHead } from './TechnicianHead';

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

/** Some vehicles wait at the stop.  The person can always go on without the missing one. */
function SharedStopNotice({
  stop,
  origin,
  goOn,
}: {
  stop: SharedStop;
  origin: number;
  goOn: () => void;
}) {
  const names = stop.missing.join(' and ');
  const one = stop.missing.length === 1;
  const where = `the shared stop at ${formatAt(stop.sim_ms, origin)}`;
  return (
    <div className="banner banner-notice" role="status" data-shared-stop={stop.missing.join(' ')}>
      <div>
        <b>
          {stop.coming
            ? `${names} ${one ? 'is' : 'are'} still on the way to ${where}. Play goes on with all three when ${one ? 'it has' : 'they have'} arrived.`
            : `${names} ${one ? 'has' : 'have'} not reached ${where}. Play brings only ${one ? 'it' : 'them'} there and the others wait; after that Play goes on with all three.`}
        </b>
        <p>
          Going on without {one ? 'it' : 'them'} is possible, but this run then has no common
          comparison at the stop.
        </p>
      </div>
      <button type="button" className="btn" onClick={goOn}>
        Go on without {one ? 'it' : 'them'}
      </button>
    </div>
  );
}

export function ComparisonPage({
  source,
  onNewRun,
  vehicleLink,
}: {
  source: ComparisonSource;
  onNewRun?: () => void;
  /** The way to the page of one vehicle; only a live run has one. */
  vehicleLink?: (sessionId: string, code: string) => ReactNode;
}) {
  const state = useSyncExternalStore(source.subscribe, source.getState, source.getState);
  const [orderIndex, setOrderIndex] = useState(0);
  const [rulesOpen, setRulesOpen] = useState(false);
  const [commandResults, setCommandResults] = useState<CommandResult | null>(null);
  const [commandName, setCommandName] = useState<string | undefined>(undefined);
  const runKey = state.runIds?.join(',') ?? '';

  useEffect(() => {
    setCommandResults(null);
    setCommandName(undefined);
  }, [runKey]);

  const words = state.words;
  const hasData = state.vehicles.length > 0;
  const origin = state.timeOriginSimMs;
  const timedVehicleCount = state.vehicles.filter((vehicle) => {
    const at = state.vehiclePositionMs[vehicle.vehicle.synthetic_code];
    return at !== null && at !== undefined;
  }).length;
  const timingKnown = origin !== null && timedVehicleCount > 0;
  const positionSimMs =
    origin !== null && state.positionMs !== null ? origin + state.positionMs : null;

  const allEntries = useMemo<VehicleEntry[]>(() => {
    if (origin === null) return [];
    return state.vehicles.map((vehicle) => {
      const vehiclePosition = state.vehiclePositionMs[vehicle.vehicle.synthetic_code];
      return {
        vehicle,
        assessment: assessVehicle(vehicle, origin + (vehiclePosition ?? 0), origin),
      };
    });
  }, [state.vehicles, state.vehiclePositionMs, origin]);
  const timedEntries = allEntries.filter((entry) => {
    const at = state.vehiclePositionMs[entry.vehicle.vehicle.synthetic_code];
    return at !== null && at !== undefined;
  });

  const permutations = useMemo(() => permutationsOf(allEntries.length), [allEntries.length]);
  const currentOrder = permutations[orderIndex % permutations.length] ?? [];
  const entries = currentOrder
    .map((index) => allEntries[index])
    .filter((entry): entry is VehicleEntry => entry !== undefined);
  const orderLabel =
    permutations.length > 1
      ? `${(orderIndex % permutations.length) + 1} of ${permutations.length}`
      : null;
  const headline = buildHeadline(
    timedEntries,
    state.ended,
    words.comparisonTitle,
    state.positionMs !== null,
    state.vehicles.length,
  );
  const resultSimMs = allEntries[0]?.vehicle.result?.sim_ms ?? null;
  const playback = state.ended ? 'ended' : state.paused ? 'paused' : 'playing';
  const linkWord =
    state.link === 'live'
      ? words.linkLive
      : state.link === 'reconnecting'
        ? words.linkReconnecting
        : state.link === 'elsewhere'
          ? (words.linkElsewhere ?? null)
          : state.link === 'restart-paused'
            ? words.linkRestartPaused
            : state.link === 'ended'
              ? words.linkEnded
              : null;

  async function run(
    action: () => ReturnType<ComparisonSource['play']>,
    name?: string,
  ): Promise<void> {
    const result = commandResultOf(await action());
    if (result !== null) {
      setCommandResults(result);
      setCommandName(name);
    }
  }

  const notCurrent = state.link === 'reconnecting' || state.link === 'elsewhere';
  const saveReport = (code: string, format: ReportFormat): void => {
    const id = state.vehicleSessionIds?.[code];
    if (id !== undefined)
      void run(() => source.saveReport?.(id, format), `${format.toUpperCase()} report`);
  };

  const actions = {
    play: () => void run(() => source.play(), 'Play'),
    pause: () => void run(() => source.pause(), 'Pause'),
    seek: (positionMs: number) => void run(() => source.seek(positionMs), 'Seek'),
    seekToEnd: () => void run(() => source.seekToEnd(), 'Continue to end'),
    setSpeed: (multiplier: number) =>
      void run(() => source.setSpeed(multiplier), `Speed ${multiplier}x`),
    restart: () => void run(() => source.restart(), 'Restart'),
    changeOrder: () => setOrderIndex((value) => (value + 1) % Math.max(1, permutations.length)),
  };

  return (
    <div className="app-shell">
      <a className="skip-link" href="#comparison">
        Skip to the comparison
      </a>
      {import.meta.env.LIVE_DOCUMENT ? (
        <TechnicianHead mark={words.mark} notice={words.notice} />
      ) : (
        <div className="site-header">
          <header className="topbar">
            <div className="topbar-inner">
              <div className="brand">
                <span>OTA Diagnostic Simulator</span>
                <span className="recorded-mark">{words.mark}</span>
              </div>
            </div>
          </header>
          <p className="data-notice">{words.notice}</p>
        </div>
      )}

      <main
        id="comparison"
        tabIndex={-1}
        data-source-status={state.status}
        data-playback={playback}
      >
        {linkWord !== null && (
          <div className="link-state" data-link={state.link} role="status">
            {linkWord}
            {state.link === 'elsewhere' && source.continueHere !== undefined && (
              <button type="button" className="btn" onClick={() => source.continueHere?.()}>
                {words.continueHere}
              </button>
            )}
          </div>
        )}

        {state.lastMessageAt !== null && state.lastMessageAt !== undefined && (
          <p className="last-update">
            Last update {formatClock(state.lastMessageAt)}, clock time
            {notCurrent && '. The values are from then.'}
          </p>
        )}

        {!hasData && state.status === 'loading' && (
          <section className="state-panel" role="status" aria-live="polite">
            <h1>{words.loadingTitle}</h1>
            <p>{words.loadingBody}</p>
          </section>
        )}

        {!hasData && state.status === 'error' && (
          <section className="state-panel" role="alert">
            <h1>The comparison could not be loaded</h1>
            <p>{state.error ?? words.errorFallback}</p>
            <button
              type="button"
              className="btn btn-primary"
              onClick={() => void run(() => source.retry())}
            >
              Try again
            </button>
            {onNewRun !== undefined && (
              <button type="button" className="btn" onClick={onNewRun}>
                Compare 50% Conditions
              </button>
            )}
          </section>
        )}

        {!hasData && state.status === 'ready' && (
          <section className="state-panel" role="status">
            <h1>{words.emptyTitle}</h1>
            <p>{words.emptyBody}</p>
            <button type="button" className="btn" onClick={() => void run(() => source.retry())}>
              Try again
            </button>
            {onNewRun !== undefined && (
              <button type="button" className="btn" onClick={onNewRun}>
                Compare 50% Conditions
              </button>
            )}
          </section>
        )}

        {hasData && (
          <>
            {state.notice !== null && state.notice !== undefined && (
              <div className="banner banner-notice" role="alert">
                <div>
                  <b>{state.notice}</b>
                </div>
                <button type="button" className="btn" onClick={() => source.dismissNotice?.()}>
                  Close
                </button>
              </div>
            )}
            {state.status === 'error' && (
              <div className="banner banner-error" role="alert">
                <div>
                  <b>{state.error ?? words.bannerErrorFallback}</b>
                  <p>The table below still shows the last state already received.</p>
                </div>
                <button
                  type="button"
                  className="btn"
                  onClick={() => void run(() => source.retry())}
                >
                  Try again
                </button>
              </div>
            )}
            {state.status === 'loading' && (
              <div className="banner banner-loading" role="status">
                <span>{words.loadingMore}</span>
                <span>
                  {positionSimMs !== null && origin !== null
                    ? `Still showing ${formatAt(positionSimMs, origin)}.`
                    : words.downloadNotStarted}
                </span>
              </div>
            )}
            {!timingKnown && (
              <section className="state-panel timing-panel" role="status">
                <h2>{words.downloadNotStarted}</h2>
              </section>
            )}
            {timingKnown && origin !== null && (
              <>
                <div className="page-head">
                  <h1>{headline.title}</h1>
                  <p className="sub">
                    {headline.subtitle}
                    {resultSimMs !== null && state.positionMs !== null && (
                      <> Engine result at {formatAt(resultSimMs, origin)}.</>
                    )}
                  </p>
                </div>
                <MatrixTable
                  entries={entries}
                  positionMs={state.positionMs}
                  vehiclePositionMs={state.vehiclePositionMs}
                  axisMaxMs={state.axisMaxMs}
                  t0SimMs={origin}
                  rulesOpen={rulesOpen}
                  onToggleRules={() => setRulesOpen((value) => !value)}
                  provenance={state.provenance}
                  words={words}
                  notCurrent={notCurrent}
                  notCurrentNote={
                    state.link === 'elsewhere' ? words.notCurrentElsewhere : words.linkReconnecting
                  }
                  remainingMs={state.remainingMs}
                  onSaveReport={source.saveReport === undefined ? undefined : saveReport}
                  vehicleLink={
                    vehicleLink === undefined
                      ? undefined
                      : (code) => {
                          const id = state.vehicleSessionIds?.[code];
                          return id === undefined ? null : vehicleLink(id, code);
                        }
                  }
                />
              </>
            )}
            {state.sharedStop && source.playWithoutWaiting !== undefined && (
              <SharedStopNotice
                stop={state.sharedStop}
                origin={origin ?? 0}
                goOn={() => void run(() => source.playWithoutWaiting?.(), 'Play')}
              />
            )}
            {(commandResults ?? state.lastResults) !== null &&
              (commandResults ?? state.lastResults) !== undefined && (
                <CommandResults
                  results={commandResults ?? state.lastResults ?? []}
                  vehicleSessionIds={state.vehicleSessionIds}
                  command={commandName ?? state.lastCommand ?? undefined}
                  onRepeat={() => void run(() => repeatCommand(source), 'Repeat')}
                  onStartVehicle={
                    source.startVehicle === undefined
                      ? undefined
                      : (vehicleId) =>
                          void run(
                            () => source.startVehicle?.(vehicleId) ?? Promise.resolve([]),
                            'Start',
                          )
                  }
                />
              )}
            <TransportDock
              state={state}
              actions={actions}
              onNewRun={onNewRun}
              canChangeOrder={permutations.length > 1}
              orderLabel={orderLabel}
            />
          </>
        )}
      </main>
    </div>
  );
}
