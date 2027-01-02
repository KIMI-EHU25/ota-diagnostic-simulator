import { useMemo, useState, useSyncExternalStore, type ReactNode } from 'react';
import type { ComparisonSource, ReportFormat } from '@/source';
import { ASSESSMENT_WORDS, runWords } from '@/diagnosis/detail';
import type { FindingView } from '@/contracts';
import { NO_CAUSE_NOTE, assessVehicle, nextCheckText, titleForFinding } from '@/diagnosis';
import { checksCell, conclusionCell, notKnownReason } from '@/components/Conclusion';
import { EventLog } from '@/components/EventLog';
import { FindingPanel } from '@/components/FindingPanel';
import { HistoryCharts } from '@/components/HistoryCharts';
import { PolicyPanel } from '@/components/PolicyPanel';
import { StageList, VehicleFacts } from '@/components/VehicleFacts';
import { formatAt, formatClock } from '@/format';
import { Failed, Loading } from '@/frame';
import { TechnicianHead } from './TechnicianHead';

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
  const [opened, setOpened] = useState<ReadonlySet<string>>(new Set());
  const [saved, setSaved] = useState('');
  const save = (format: ReportFormat): void => {
    const what = `${format.toUpperCase()} report`;
    setSaved(`${what}: asked for`);
    void source.saveReport?.(state.vehicleSessionIds?.[code] ?? '', format).then((results) => {
      if (results) setSaved(`${what}: ${results[0]?.reason ?? 'not saved'}`);
    });
  };
  const code = vehicle?.vehicle.synthetic_code ?? '';
  const findings = vehicle?.findings;
  const evidence = detail?.history.evidence;
  /** The reports of all opened findings, now and in their history, for the charts. */
  const marks = useMemo(() => {
    const numbers = (findings ?? [])
      .filter((one) => opened.has(one.occurrence_id))
      .flatMap((one) => [one, ...one.evidence_history])
      .flatMap((one) => one.sample_refs);
    return [...new Set(numbers)]
      .sort((a, b) => a - b)
      .map((number) => evidence?.get(number))
      .filter((report) => report !== undefined);
  }, [findings, evidence, opened]);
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
      <TechnicianHead mark={words.mark} notice={words.notice} />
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
            <Failed title="The vehicle could not be loaded" onRetry={() => void source.retry()}>
              {state.error ?? words.errorFallback}
            </Failed>
          ) : (
            <Loading title="Loading the vehicle…">{words.loadingBody}</Loading>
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
              {source.saveReport !== undefined && (
                <div className="save-report">
                  <span>Save the report</span>
                  {(['html', 'json'] as const).map((format) => (
                    <button
                      key={format}
                      type="button"
                      className="btn btn-small"
                      onClick={() => save(format)}
                    >
                      {format.toUpperCase()}
                      <span className="vh"> report of {code}</span>
                    </button>
                  ))}
                  <span className="save-result" role="status">
                    {saved}
                  </span>
                </div>
              )}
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
            <section className="panel" aria-labelledby="findings-heading">
              <h2 id="findings-heading">Findings and their evidence</h2>
              {vehicle.findings.length === 0 && (
                <p>The engine has found nothing so far that a rule describes.</p>
              )}
              {vehicle.findings.map((finding) => (
                <FindingPanel
                  key={finding.occurrence_id}
                  finding={finding}
                  open={opened.has(finding.occurrence_id)}
                  onToggle={() => setOpened(toggled(opened, finding.occurrence_id))}
                  evidence={detail.history.evidence}
                  evidenceState={detail.evidence_state}
                  ageMs={assessment.ageMs}
                  t0SimMs={t0}
                />
              ))}
            </section>
            <section className="panel" aria-labelledby="charts-heading">
              <h2 id="charts-heading">Reports over virtual time</h2>
              <HistoryCharts
                history={detail.history}
                marks={marks}
                nowSimMs={detail.evaluated_sim_ms}
                silent={detail.evidence_state === 'STALE' || detail.evidence_state === 'ENDED'}
                t0SimMs={t0}
              />
            </section>
            <section className="panel" aria-labelledby="stages-heading">
              <h2 id="stages-heading">Reported stages so far</h2>
              <StageList
                stages={detail.history.stages}
                complete={detail.history.read >= detail.history.events}
                t0SimMs={t0}
              />
            </section>
            <section className="panel" aria-labelledby="log-heading">
              <h2 id="log-heading">Event log</h2>
              <EventLog history={detail.history} findings={vehicle.findings} t0SimMs={t0} />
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

function toggled(opened: ReadonlySet<string>, id: string): ReadonlySet<string> {
  const next = new Set(opened);
  if (!next.delete(id)) next.add(id);
  return next;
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
