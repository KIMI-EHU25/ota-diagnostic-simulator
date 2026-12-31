import { useMemo, useState } from 'react';
import type { FindingView, LogLine, VehicleHistory } from '@/contracts';
import { eventWords, logDetail, logSeverity } from '@/diagnosis/detail';
import { severityWords } from '@/diagnosis';
import { formatAt, formatStage, tOf } from '@/format';

const ALL = '';
/** A filter value of its own: most events have no severity, and some come before any report. */
export const NONE = 'NONE';

export interface LogFilter {
  from: string;
  to: string;
  severity: string;
  stage: string;
  type: string;
}
export const EVERYTHING: LogFilter = { from: '', to: '', severity: ALL, stage: ALL, type: ALL };
const seconds = (text: string): number | null =>
  text.trim() === '' || !Number.isFinite(Number(text)) ? null : Number(text);

/** The kept events that fit the filter, the newest first, each with the severity of its finding. */
export function filterLog(
  log: readonly LogLine[],
  findings: readonly FindingView[],
  filter: LogFilter,
  t0: number,
): { line: LogLine; severity: FindingView['severity'] | null }[] {
  const from = seconds(filter.from);
  const to = seconds(filter.to);
  const fits = (wanted: string, value: string | null): boolean =>
    wanted === ALL || wanted === (value ?? NONE);
  return log
    .map((line) => ({ line, severity: logSeverity(line, findings) }))
    .filter(({ line, severity }) => {
      const at = tOf(line.sim_ms, t0);
      return (
        (from === null || at >= from) &&
        (to === null || at <= to) &&
        fits(filter.severity, severity) &&
        fits(filter.stage, line.stage) &&
        fits(filter.type, line.event_type)
      );
    })
    .reverse();
}

/** The list of events, the newest first.  A filter changes this list and nothing else. */
export function EventLog({
  history,
  findings,
  t0SimMs: t0,
}: {
  history: VehicleHistory;
  findings: readonly FindingView[];
  t0SimMs: number;
}) {
  const [filter, setFilter] = useState(EVERYTHING);
  const lines = useMemo(
    () => filterLog(history.log, findings, EVERYTHING, t0),
    [history.log, findings, t0],
  );
  const found = useMemo(
    () => filterLog(history.log, findings, filter, t0),
    [history.log, findings, filter, t0],
  );
  const options = (values: readonly (string | null)[], words: (value: string) => string) =>
    [...new Set(values)].map((value) => ({
      value: value ?? NONE,
      label: value === null ? 'None' : words(value),
    }));

  function choice(
    name: 'severity' | 'stage' | 'type',
    label: string,
    all: string,
    values: readonly { value: string; label: string }[],
  ) {
    return (
      <label>
        {label}{' '}
        <select
          value={filter[name]}
          onChange={(event) => setFilter({ ...filter, [name]: event.target.value })}
        >
          <option value={ALL}>{all}</option>
          {values.map((one) => (
            <option key={one.value} value={one.value}>
              {one.label}
            </option>
          ))}
        </select>
      </label>
    );
  }
  const time = (name: 'from' | 'to', label: string) => (
    <label>
      {label}{' '}
      <input
        type="number"
        step="1"
        value={filter[name]}
        onChange={(event) => setFilter({ ...filter, [name]: event.target.value })}
      />
    </label>
  );

  return (
    <>
      <form className="log-filter" onSubmit={(event) => event.preventDefault()}>
        {time('from', 'From t =')}
        {time('to', 'to t =')}
        {choice(
          'severity',
          'Severity',
          'All',
          options(
            lines.map(({ severity }) => severity),
            (value) => severityWords(value as FindingView['severity']),
          ),
        )}
        {choice(
          'stage',
          'Reported stage',
          'All',
          options(
            lines.map(({ line }) => line.stage),
            formatStage,
          ),
        )}
        {choice(
          'type',
          'Type',
          'All',
          options(
            lines.map(({ line }) => line.event_type),
            eventWords,
          ),
        )}
        <button type="button" className="btn btn-small" onClick={() => setFilter(EVERYTHING)}>
          Show all
        </button>
      </form>
      <p className="sub" role="status" data-log-count={found.length}>
        {found.length} of {lines.length} lines, the newest first.
        {history.log_left_out > 0 &&
          ` ${history.log_left_out} older lines are not kept on this page, reports without a change first. The backend has all of them.`}
      </p>
      <div className="table-scroll" role="region" aria-label="Event log" tabIndex={0}>
        <table className="log">
          <thead>
            <tr>
              <th scope="col">Time</th>
              <th scope="col">Event</th>
              <th scope="col">Reported stage</th>
              <th scope="col">Severity</th>
            </tr>
          </thead>
          <tbody>
            {found.map(({ line, severity }) => (
              <tr key={line.event_id} data-event={line.event_id} data-type={line.event_type}>
                <th scope="row">{formatAt(line.sim_ms, t0)}</th>
                <td>
                  <b>{eventWords(line.event_type)}</b> {logDetail(line)}
                </td>
                <td>{line.stage === null ? '–' : formatStage(line.stage)}</td>
                <td>{severity === null ? '–' : severityWords(severity)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {found.length === 0 && <p className="muted">No line fits these filters.</p>}
      </div>
    </>
  );
}
