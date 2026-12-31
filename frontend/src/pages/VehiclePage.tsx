import { useMemo, useSyncExternalStore, type ReactNode } from 'react';
import type { ComparisonSource } from '@/source';
import { ASSESSMENT_WORDS, runWords } from '@/diagnosis/detail';
import type { FindingView } from '@/contracts';
import { NO_CAUSE_NOTE, assessVehicle, nextCheckText, titleForFinding } from '@/diagnosis';
import { checksCell, conclusionCell, notKnownReason } from '@/components/Conclusion';
import { PolicyPanel } from '@/components/PolicyPanel';
import { StageList, VehicleFacts } from '@/components/VehicleFacts';
import { formatAt, formatClock } from '@/format';

const NAMES: Record<string, string> = {
  stage: 'stage',
  owner_display_pct: 'displayed progress',
  received_progress_pct: 'received progress',
  throughput_mbps: 'throughput',
  connected: 'connection',
  retries: 'retries',
  latency_ms: 'latency',
  storage_available_bytes: 'free storage',
  reported_version: 'version',
};

/**
 * One vehicle: what is known now, how old it is, what the engine found and on which reports.
 * The page only looks: it has no control that sends a command.
 */
export function VehiclePage({ source, back }: { source: ComparisonSource; back: ReactNode }) {
  const state = useSyncExternalStore(source.subscribe, source.getState, source.getState);
  const { words, link } = state;
  const detail = state.detail ?? null;
  const vehicle = state.vehicles[0];
  const origin = state.timeOriginSimMs;
  const t0 = origin ?? 0;
  const assessment = useMemo(
    () =>
      vehicle === undefined || detail === null
        ? null
        : assessVehicle(vehicle, detail.evaluated_sim_ms, t0),
    [vehicle, detail, t0],
  );
  const linkWord = {
    none: null,
    live: words.linkLive,
    reconnecting: words.linkReconnecting,
    elsewhere: words.linkElsewhere ?? null,
    'restart-paused': words.linkPausedHere ?? words.linkRestartPaused,
    ended: words.linkEnded,
  }[link];
  const notCurrent = link === 'reconnecting' || link === 'elsewhere';

  return (
    <div className="app-shell">
      <a className="skip-link" href="#vehicle">
        Skip to the vehicle
      </a>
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
      <main id="vehicle" className="vehicle-page" tabIndex={-1} data-source-status={state.status}>
        <nav aria-label="Pages">{back}</nav>
        {linkWord !== null && (
          <div className="link-state" data-link={link} role="status">
            {linkWord}
            {link === 'elsewhere' && source.continueHere !== undefined && (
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
        {(detail === null || vehicle === undefined || assessment === null) &&
          (state.status === 'error' ? (
            <section className="state-panel" role="alert">
              <h1>The vehicle could not be loaded</h1>
              <p>{state.error ?? words.errorFallback}</p>
              <button type="button" className="btn btn-primary" onClick={() => void source.retry()}>
                Try again
              </button>
            </section>
          ) : (
            <section className="state-panel" role="status">
              <h1>Loading the vehicle…</h1>
              <p>{words.loadingBody}</p>
            </section>
          ))}
        {detail !== null && vehicle !== undefined && assessment !== null && (
          <>
            {state.status === 'error' && (
              <div className="banner banner-error" role="alert">
                <b>{state.error ?? words.bannerErrorFallback}</b>
                <button type="button" className="btn" onClick={() => void source.retry()}>
                  Try again
                </button>
              </div>
            )}
            <div className="page-head">
              <h1>{vehicle.vehicle.synthetic_code}</h1>
              <p data-run={detail.runner_state}>{runWords(detail)}</p>
              <p className="sub">
                State at {formatAt(detail.evaluated_sim_ms, t0)} in virtual time.{' '}
                {origin === null
                  ? 'No download was reported yet, so times count from the start of the simulation.'
                  : 'Times count from the first report of the download.'}
              </p>
            </div>
            <div
              className={`vehicle-now${notCurrent ? ' is-not-current' : ''}`}
              data-not-current={notCurrent ? 'true' : undefined}
            >
              {notCurrent && (
                <p className="not-current-note">
                  {link === 'elsewhere' ? words.notCurrentElsewhere : words.linkReconnecting}
                </p>
              )}
              <section className="panel panel-facts" aria-labelledby="facts-heading">
                <h2 id="facts-heading">Observed: what the reports say</h2>
                <VehicleFacts
                  vehicle={vehicle.vehicle}
                  detail={detail}
                  assessment={assessment}
                  t0SimMs={t0}
                />
              </section>
              <section className="panel panel-assessment" aria-labelledby="assessment-heading">
                <h2 id="assessment-heading">Assessment: what the engine concludes</h2>
                <p className="assessment-state" data-assessment={assessment.assessment ?? 'NONE'}>
                  {assessment.assessment === null
                    ? 'No present assessment'
                    : ASSESSMENT_WORDS[assessment.assessment]}
                </p>
                {conclusionCell({ vehicle, assessment }, t0)}
                <h3 className="checks-heading">Which checks were made?</h3>
                {checksCell({ vehicle, assessment })}
              </section>
              <section className="panel panel-unknown" aria-labelledby="unknown-heading">
                <h2 id="unknown-heading">Not known</h2>
                <NotKnown
                  reason={notKnownReason({ vehicle, assessment })}
                  ended={vehicle.findings.filter((one) => one.status === 'ENDED_UNRESOLVED')}
                  names={Object.entries(detail.readings)
                    .filter(([name, one]) => name in NAMES && one.state !== 'CURRENT')
                    .map(([name]) => NAMES[name])}
                />
              </section>
              <section className="panel panel-next" aria-labelledby="next-heading">
                <h2 id="next-heading">Recommended next check</h2>
                <p data-next-check>{nextCheckText(assessment)}</p>
                <p className="sub">From the diagnostic policy. It is a check, not a repair.</p>
              </section>
            </div>
            <section className="panel" aria-labelledby="stages-heading">
              <h2 id="stages-heading">Reported stages so far</h2>
              <StageList
                stages={detail.history.stages}
                complete={detail.history.read >= detail.history.events}
                t0SimMs={t0}
              />
            </section>
            <section className="panel" aria-labelledby="policy-heading">
              <h2 id="policy-heading">Diagnostic policy of this session</h2>
              <PolicyPanel policy={detail.policy} />
            </section>
          </>
        )}
      </main>
    </div>
  );
}

function NotKnown({
  reason,
  ended,
  names,
}: {
  reason: string;
  /** They ended without a recovery, so what they left open is still open. */
  ended: readonly FindingView[];
  names: readonly string[];
}) {
  return (
    <>
      {reason !== '' && <p data-not-known>{reason}</p>}
      {ended.map((one) => (
        <p key={one.occurrence_id}>
          {titleForFinding(one)}, ended without recovery: {one.uncertainty}
        </p>
      ))}
      {names.length > 0 && <p>No present value for: {names.join(', ')}.</p>}
      {reason === '' && names.length === 0 && ended.length === 0 && (
        <p>All values are reported, and the engine names no uncertainty for this moment.</p>
      )}
      <p className="sub">{NO_CAUSE_NOTE}</p>
    </>
  );
}
