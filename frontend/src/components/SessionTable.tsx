/** Sessions as a table: on the overview the newest ones, in the history a page of all. */

import { Fragment, type ReactNode } from 'react';
import type { ReportFormat } from '@/source';
import type { SessionRow } from '@/source/live';
import { formatSecondsValue } from '@/format';

const two = (value: number): string => String(value).padStart(2, '0');

/** Day and time by the clock of this computer. */
export function formatMoment(clock: number): string {
  const at = new Date(clock);
  const day = `${at.getFullYear()}-${two(at.getMonth() + 1)}-${two(at.getDate())}`;
  return `${day} ${two(at.getHours())}:${two(at.getMinutes())}:${two(at.getSeconds())}`;
}

export const RUNNER_WORDS: Record<SessionRow['runner'], string> = {
  CREATED: 'Not started',
  RUNNING: 'Running',
  OPERATOR_PAUSED: 'Paused',
  RESTART_PAUSED: 'Paused by a backend restart',
  FINISHED: 'Ended',
  CANCELLED: 'Cancelled',
};

/** What the reports of the vehicle say about the end; never more than they do. */
export const OUTCOME_WORDS: Record<SessionRow['outcome'], string> = {
  PENDING: 'Not known',
  COMPLETED: 'Completed',
  FAILED: 'Failed',
  CANCELLED: 'Cancelled by the vehicle',
  UNCONFIRMED: 'Unconfirmed',
};

export function SessionTable({
  rows,
  caption,
  link,
  onSave,
}: {
  rows: readonly SessionRow[];
  caption: string;
  /** The way to the vehicle of a session; the whole row leads there. */
  link: (row: SessionRow, text: ReactNode) => ReactNode;
  onSave?: (row: SessionRow, format: ReportFormat) => void;
}) {
  return (
    // The frame scrolls sideways on a narrow screen, so it has to be reached by key as well.
    <div className="session-scroll" role="region" aria-label={caption} tabIndex={0}>
      <table className="sessions">
        <caption className="vh">{caption}</caption>
        <thead>
          <tr>
            <th scope="col">Session</th>
            <th scope="col">Vehicle</th>
            <th scope="col">Version from</th>
            <th scope="col">Version to</th>
            <th scope="col">Started, clock time</th>
            <th scope="col">Duration, virtual time</th>
            <th scope="col">Simulation</th>
            <th scope="col">Reported end</th>
            {onSave !== undefined && <th scope="col">Save the report</th>}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.id} data-session={row.id}>
              <th scope="row">{link(row, row.id)}</th>
              <td data-cell="vehicle">{row.code}</td>
              <td data-cell="from">{row.from}</td>
              <td data-cell="to">{row.to}</td>
              <td data-cell="started">
                {row.startedAt === null ? '–' : formatMoment(row.startedAt)}
              </td>
              <td data-cell="duration">{formatSecondsValue(row.simMs)}</td>
              <td data-cell="runner">{RUNNER_WORDS[row.runner]}</td>
              <td data-cell="outcome">{OUTCOME_WORDS[row.outcome]}</td>
              {onSave !== undefined && (
                <td data-cell="report">
                  {(['html', 'json'] as const).map((format) => (
                    <Fragment key={format}>
                      <button
                        type="button"
                        className="btn btn-small"
                        onClick={() => onSave(row, format)}
                      >
                        {format.toUpperCase()}
                        <span className="vh"> report of {row.code}</span>
                      </button>{' '}
                    </Fragment>
                  ))}
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
