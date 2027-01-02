/** All sessions in numbers, the findings that are open, and the two ways to begin. */

import { useEffect, useState, type ReactNode } from 'react';
import type { Overview, Reading, SessionRow } from '@/source/live';
import { SEVERITIES } from '@/source/live';
import { PageLink } from '@/frame';
import { NotRead, NothingHere, ReadingNote, useReading } from '@/components/ReadingNote';
import { SessionTable } from '@/components/SessionTable';
import { findingCodeTitle, severityWords } from '@/diagnosis';
import { formatPercent, formatSecondsValue } from '@/format';
import { TechnicianPage } from './TechnicianHead';
import { vehicleAddress } from './live-runs';

const LETTERS = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ';

/** A vehicle code that says nothing: ten random characters, all equally likely. */
export function neutralCode(
  random: (bytes: Uint8Array<ArrayBuffer>) => unknown = (bytes) => crypto.getRandomValues(bytes),
): string {
  let code = '';
  while (code.length < 10) {
    const bytes = new Uint8Array(20);
    random(bytes);
    // 252 is the largest multiple of 36 in a byte; above it the first letters would be likelier.
    for (const byte of bytes) if (byte < 252 && code.length < 10) code += LETTERS[byte % 36];
  }
  return `SYN-${code}`;
}

/** Two clicks within this time are one press. */
export const ONE_PRESS_MS = 1_000;

/**
 * An ordinary link to the lab, with a new code for each press.  The code names the demo: who
 * comes twice with the same one gets the same session.  So a double click must not change it,
 * and a page that Back has restored must not offer the old one again.
 */
function LaunchLink() {
  const [code, setCode] = useState(neutralCode);
  useEffect(() => {
    const restored = (event: PageTransitionEvent): void => {
      if (event.persisted) setCode(neutralCode());
    };
    window.addEventListener('pageshow', restored);
    return () => window.removeEventListener('pageshow', restored);
  }, []);
  const pressed = (): void => {
    setTimeout(() => setCode(neutralCode()), ONE_PRESS_MS);
  };
  return (
    <a
      className="btn btn-primary"
      href={`lab.html?launch=${code}`}
      onClick={pressed}
      onAuxClick={pressed}
    >
      Launch Demo Scenario
    </a>
  );
}

function NoData() {
  return <span className="no-data">No data</span>;
}

function Share({ value }: { value: string | null }) {
  return value === null ? <NoData /> : <span className="number">{formatPercent(value)}</span>;
}

function VirtualTime({ ms }: { ms: number | null }) {
  return ms === null ? <NoData /> : <span className="number">{formatSecondsValue(ms)}</span>;
}

function Figure({
  name,
  title,
  children,
  note,
}: {
  name: string;
  title: string;
  children: ReactNode;
  note?: ReactNode;
}) {
  return (
    <div className="figure" data-figure={name}>
      <dt>{title}</dt>
      <dd>
        {children}
        {note !== undefined && <small>{note}</small>}
      </dd>
    </div>
  );
}

/** "2 unconfirmed, 1 cancelled": only what there is. */
function parts(list: readonly (readonly [number, string])[]): string {
  return list
    .filter(([count]) => count > 0)
    .map(([count, word]) => `${count} ${word}`)
    .join(', ');
}

function Numbers({
  overview,
  open,
}: {
  overview: Overview;
  open: (row: { id: string }, text: ReactNode) => ReactNode;
}) {
  const { groups, rates, durations, openFindings, recent, total } = overview;
  const active = groups.created + groups.running + groups.paused;
  const notCounted = parts([
    [groups.unconfirmed, 'unconfirmed'],
    [groups.cancelled, 'cancelled'],
    [active, 'not over'],
  ]);
  const ends = `of ${rates.denominator} with a confirmed end`;
  const sample = `n = ${durations.sample}`;
  return (
    <>
      <section className="panel" aria-labelledby="sessions-heading">
        <h2 id="sessions-heading">Sessions</h2>
        <dl className="figures">
          <Figure name="total" title="All sessions">
            <span className="number">{total}</span>
          </Figure>
          <Figure name="vehicles" title="Different vehicles">
            <span className="number">{overview.vehicles}</span>
          </Figure>
          {(
            [
              ['created', 'Not started'],
              ['running', 'Running'],
              ['paused', 'Paused'],
              ['completed', 'Completed'],
              ['failed', 'Failed'],
              ['unconfirmed', 'Unconfirmed'],
              ['cancelled', 'Cancelled'],
            ] as const
          ).map(([name, title]) => (
            <Figure key={name} name={name} title={title}>
              <span className="number">{groups[name]}</span>
            </Figure>
          ))}
        </dl>
        <p className="sub">
          Each session is in one of the seven groups. Unconfirmed: the simulation has ended, and no
          report says how the update ended.
        </p>
      </section>

      <section className="panel" aria-labelledby="ends-heading">
        <h2 id="ends-heading">Confirmed ends</h2>
        <dl className="figures">
          <Figure name="completed-share" title="Completed" note={ends}>
            <Share value={rates.completed} />
          </Figure>
          <Figure name="failed-share" title="Failed" note={ends}>
            <Share value={rates.failed} />
          </Figure>
        </dl>
        <p className="sub" data-not-counted>
          {notCounted === ''
            ? 'Every session has a confirmed end.'
            : `Not part of these shares: ${notCounted}.`}
        </p>
      </section>

      <section className="panel" aria-labelledby="durations-heading">
        <h2 id="durations-heading">Duration of completed updates, in virtual time</h2>
        <dl className="figures">
          <Figure name="median" title="Median" note={sample}>
            <VirtualTime ms={durations.medianMs} />
          </Figure>
          <Figure name="p95" title="95 of 100 took at most (P95)" note={sample}>
            <VirtualTime ms={durations.p95Ms} />
          </Figure>
        </dl>
        <p className="sub" data-left-out>
          From the first report of the download to the final report.
          {durations.leftOut > 0 &&
            ` Left out: ${durations.leftOut} completed, because no report says when the download began.`}
        </p>
      </section>

      <section className="panel" aria-labelledby="findings-heading">
        <h2 id="findings-heading">Open findings</h2>
        <dl className="figures">
          <Figure name="findings" title="All open">
            <span className="number">{openFindings.total}</span>
          </Figure>
          {SEVERITIES.map((severity) => (
            <Figure key={severity} name={severity.toLowerCase()} title={severityWords(severity)}>
              <span className="number">{openFindings.by[severity]}</span>
            </Figure>
          ))}
        </dl>
        {openFindings.named.length > 0 && (
          <div className="session-scroll" role="region" aria-label="Open findings" tabIndex={0}>
            <table className="sessions" data-open-findings>
              <caption className="vh">Open findings, the most severe first</caption>
              <thead>
                <tr>
                  <th scope="col">Vehicle</th>
                  <th scope="col">Severity</th>
                  <th scope="col">Finding</th>
                </tr>
              </thead>
              <tbody>
                {openFindings.named.map((one) => (
                  <tr key={`${one.sessionId} ${one.code}`}>
                    <th scope="row">{open({ id: one.sessionId }, one.vehicle)}</th>
                    <td>{severityWords(one.severity)}</td>
                    <td>{findingCodeTitle(one.code)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {openFindings.total > openFindings.named.length && (
          <p className="sub">
            {openFindings.named.length} of {openFindings.total} are listed, the most severe first.
          </p>
        )}
      </section>

      <section className="panel" aria-labelledby="recent-heading">
        <h2 id="recent-heading">Newest sessions</h2>
        <SessionTable rows={recent} caption="Newest sessions" link={open} />
        <p className="sub">Durations here count from the start of the simulation.</p>
      </section>
    </>
  );
}

export function OverviewPage({
  reading,
  creating,
  onCompare,
  onOpen,
}: {
  reading: Reading<Overview>;
  creating: boolean;
  onCompare: () => void;
  onOpen: (search: string) => void;
}) {
  const state = useReading(reading);
  const { data } = state;
  const read = (): void => void reading.read();
  const open = (row: Pick<SessionRow, 'id'>, text: ReactNode): ReactNode => (
    <PageLink to={vehicleAddress(row.id, null)} open={() => onOpen(vehicleAddress(row.id, null))}>
      {text}
    </PageLink>
  );
  return (
    <TechnicianPage>
      <div className="page-head">
        <h1>Overview</h1>
        <p>Simulated updates of synthetic vehicles, run against the backend on this computer.</p>
      </div>
      <div className="begin">
        <LaunchLink />
        <button type="button" className="btn btn-primary" disabled={creating} onClick={onCompare}>
          Compare 50% Conditions
        </button>
        <p className="sub">
          Launch Demo Scenario follows one vehicle. Compare 50% Conditions follows three at the same
          time.
        </p>
      </div>
      <NotRead state={state} what="overview" onRetry={read} />
      {data !== null && (
        <>
          <ReadingNote state={state} onRead={read} />
          {data.total === 0 ? (
            <NothingHere title="No session yet">
              <p>Nothing has been simulated in this database, so there is nothing to count.</p>
            </NothingHere>
          ) : (
            <Numbers overview={data} open={open} />
          )}
        </>
      )}
    </TechnicianPage>
  );
}
