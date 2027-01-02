/** Every session that is stored, the newest first, page by page. */

import { useState, type ReactNode } from 'react';
import type { ReportFormat } from '@/source';
import type { Reading, SessionPage, SessionRow } from '@/source/live';
import { PageLink } from '@/frame';
import { NotRead, NothingHere, ReadingNote, useReading } from '@/components/ReadingNote';
import { SessionTable } from '@/components/SessionTable';
import { TechnicianPage } from './TechnicianHead';
import { historyAddress, vehicleAddress } from './live-runs';

export interface Saved {
  outcome: string;
  reason: string;
}

export function HistoryPage({
  reading,
  cursor,
  newer,
  onOpen,
  onSave,
}: {
  reading: Reading<SessionPage>;
  cursor: string | null;
  /** The page before this one, as far as this window has come through it. */
  newer: string | null | undefined;
  /** `older` says that the page behind this one is opened, so that there is a way back. */
  onOpen: (search: string, older?: boolean) => void;
  onSave: (row: SessionRow, format: ReportFormat) => Promise<Saved>;
}) {
  const state = useReading(reading);
  const [saved, setSaved] = useState<(Saved & { what: string }) | null>(null);
  const { data } = state;
  const noSuchPage = state.problem?.status === 422;
  const read = (): void => void reading.read();
  const to = (search: string, text: string, older = false): ReactNode => (
    <PageLink to={search} open={() => onOpen(search, older)}>
      {text}
    </PageLink>
  );
  const save = (row: SessionRow, format: ReportFormat): void => {
    const what = `${format.toUpperCase()} report of ${row.code}`;
    setSaved({ what, outcome: 'asked', reason: 'asked for' });
    void onSave(row, format).then((result) => setSaved({ what, ...result }));
  };
  const newest = to(historyAddress(null), 'Newest');
  return (
    <TechnicianPage>
      <div className="page-head">
        <h1>History</h1>
        <p>All stored sessions, the newest first. A row opens its vehicle.</p>
      </div>
      <NotRead
        state={state}
        what="history"
        refused={noSuchPage ? 'There is no such page of the history' : undefined}
        onRetry={noSuchPage ? undefined : read}
        action={cursor === null ? undefined : newest}
      />
      {data !== null && (
        <>
          <ReadingNote state={state} onRead={read} />
          {data.rows.length === 0 ? (
            <NothingHere title={cursor === null ? 'No session yet' : 'No older session'} />
          ) : (
            <section className="panel" aria-label="Sessions">
              <SessionTable
                rows={data.rows}
                caption="Stored sessions, the newest first"
                link={(row, text) => (
                  <PageLink
                    to={vehicleAddress(row.id, null)}
                    open={() => onOpen(vehicleAddress(row.id, null))}
                  >
                    {text}
                  </PageLink>
                )}
                onSave={save}
              />
              <p className="sub">
                Duration counts from the start of the simulation. Unconfirmed: no report says how
                the update ended, so it is neither completed nor failed.
              </p>
            </section>
          )}
          <p className="save-result" role="status">
            {saved !== null && `${saved.what}: ${saved.reason}`}
          </p>
          <nav className="pages" aria-label="Pages of the history">
            {cursor !== null && newest}
            {newer !== undefined && to(historyAddress(newer), 'Newer')}
            {data.next !== null && to(historyAddress(data.next), 'Older', true)}
          </nav>
        </>
      )}
    </TechnicianPage>
  );
}
