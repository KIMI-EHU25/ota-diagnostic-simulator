import { StrictMode, useEffect, useRef, useState, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import './technician.css';
import {
  ask,
  createLiveSource,
  createOverview,
  createSessionPage,
  saveReportFile,
  thisWindow,
  type LiveComparisonSource,
  type Reading,
  type SessionRow,
} from '@/source/live';
import type { ReportFormat } from '@/source';
import { Loading, Page, PageLink } from '@/frame';
import { ComparisonPage } from '@/pages/ComparisonPage';
import { HistoryPage, type Saved } from '@/pages/HistoryPage';
import { OverviewPage } from '@/pages/OverviewPage';
import { TechnicianHead, TechnicianPlaceContext } from '@/pages/TechnicianHead';
import { VehiclePage } from '@/pages/VehiclePage';
import {
  AddressKeeper,
  NewRunGate,
  readRunAddress,
  runAddress,
  vehicleAddress,
  type AddressRun,
} from '@/pages/live-runs';

function currentAddress(): AddressRun {
  return typeof window === 'undefined' ? { kind: 'none' } : readRunAddress(window.location.search);
}

function addressKey(address: AddressRun): string {
  if (address.kind === 'vehicle') return vehicleAddress(address.id, address.run);
  if (address.kind === 'history') return `history ${address.cursor ?? ''}`;
  return address.kind === 'run' ? address.ids.join(',') : address.kind;
}

const NOTHING_STATE = { data: null, readAt: null, problem: null, busy: false };
/** Before the first question, and where nothing can be asked, for example in a test. */
const NOTHING_READ: Reading<never> = {
  getState: () => NOTHING_STATE,
  subscribe: () => () => undefined,
  read: () => Promise.resolve(),
  dispose: () => undefined,
};

/** Reads for as long as the view is open. */
function useReadingWhileOpen<T>(make: () => Reading<T>, key: string): Reading<T> {
  const [made, setMade] = useState<{ key: string; reading: Reading<T> } | null>(null);
  useEffect(() => {
    const reading = make();
    setMade({ key, reading });
    void reading.read();
    return () => reading.dispose();
    // `make` belongs to the key.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return made?.key === key ? made.reading : NOTHING_READ;
}

function OverviewView(props: Omit<Parameters<typeof OverviewPage>[0], 'reading'>) {
  return <OverviewPage reading={useReadingWhileOpen(createOverview, 'overview')} {...props} />;
}

async function saveReport(row: SessionRow, format: ReportFormat): Promise<Saved> {
  const { signal } = new AbortController();
  return saveReportFile(
    (path, init, read) => ask(fetch, `/api/v1${path}`, { ...init, signal }, read),
    thisWindow().save,
    row,
    format,
  );
}

function HistoryView(props: Omit<Parameters<typeof HistoryPage>[0], 'reading' | 'onSave'>) {
  const { cursor } = props;
  const reading = useReadingWhileOpen(() => createSessionPage(cursor), `history ${cursor ?? ''}`);
  return <HistoryPage key={cursor ?? ''} reading={reading} onSave={saveReport} {...props} />;
}

export function LiveApp({ initialSearch }: { initialSearch?: string } = {}) {
  const readInitial = (): AddressRun =>
    initialSearch !== undefined ? readRunAddress(initialSearch) : currentAddress();
  const [address, setAddress] = useState<AddressRun>(readInitial);
  const [source, setSource] = useState<LiveComparisonSource | null>(null);
  const [creating, setCreating] = useState(false);
  const sourceRef = useRef<LiveComparisonSource | null>(null);
  const addressRef = useRef<AddressRun>(address);
  const gate = useRef(new NewRunGate());
  const keeper = useRef(new AddressKeeper());
  /** For each page of the history the one before it, as far as this window has come. */
  const newerOf = useRef(new Map<string, string | null>());

  const searchNow = (): string => (typeof window === 'undefined' ? '' : window.location.search);

  function writeAddress(next: string): void {
    if (typeof window === 'undefined') return;
    window.history.pushState({}, '', `${window.location.pathname}${next}`);
    const parsed = readRunAddress(next);
    addressRef.current = parsed;
    setAddress(parsed);
  }

  function adopt(sourceToAdopt: LiveComparisonSource | null, next: AddressRun): void {
    sourceRef.current = sourceToAdopt;
    setSource(sourceToAdopt);
    addressRef.current = next;
    setAddress(next);
  }

  function replaceByAddress(next: AddressRun): void {
    sourceRef.current?.dispose();
    if (next.kind === 'vehicle') {
      const opened = createLiveSource({ sessionId: next.id });
      adopt(opened, next);
      void opened.startComparison();
    } else if (next.kind === 'run') {
      const opened = createLiveSource({ sessionIds: next.ids });
      adopt(opened, next);
      keeper.current.setSource(opened, opened.getState().runIds, searchNow(), writeAddress);
      void opened.startComparison();
    } else {
      adopt(null, next);
    }
  }

  useEffect(() => {
    const first = initialSearch !== undefined ? readRunAddress(initialSearch) : currentAddress();
    if (first.kind === 'run' || first.kind === 'vehicle') replaceByAddress(first);
    const onPop = (): void => {
      const next: AddressRun =
        typeof window === 'undefined' ? { kind: 'none' } : readRunAddress(window.location.search);
      if (addressKey(next) === addressKey(addressRef.current)) return;
      replaceByAddress(next);
    };
    window.addEventListener('popstate', onPop);
    return () => {
      window.removeEventListener('popstate', onPop);
      sourceRef.current?.dispose();
    };
    // The initial address and listener are mounted once.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (source === null) return;
    keeper.current.setSource(source, source.getState().runIds, searchNow(), writeAddress);
    return source.subscribe(() => {
      keeper.current.sync(source, source.getState().runIds, searchNow(), writeAddress);
    });
    // Only a new source gets a new owner; ids and address follow through the keeper.
  }, [source]);

  /** Another view of this document: the old source is closed. */
  function openView(search: string): void {
    if (search !== window.location.search)
      window.history.pushState({}, '', `${window.location.pathname}${search}`);
    replaceByAddress(readRunAddress(search));
    window.scrollTo(0, 0);
  }

  async function newRun(): Promise<void> {
    if (creating) return;
    setCreating(true);
    try {
      await gate.current.run(async () => {
        if (sourceRef.current === null) {
          const made = createLiveSource();
          sourceRef.current = made;
          setSource(made);
        }
        return sourceRef.current.startComparison();
      });
    } finally {
      setCreating(false);
    }
  }

  function view(): ReactNode {
    if (source !== null && address.kind === 'vehicle') {
      return (
        <VehiclePage
          source={source}
          back={
            <PageLink
              to={address.run === null ? '?' : runAddress(address.run)}
              open={() => openView(address.run === null ? '' : runAddress(address.run))}
            >
              {address.run === null ? 'To the overview' : 'Back to the comparison'}
            </PageLink>
          }
        />
      );
    }

    if (source !== null) {
      return (
        <ComparisonPage
          source={source}
          onNewRun={() => void newRun()}
          vehicleLink={(id, code) => (
            <PageLink
              to={vehicleAddress(id, source.getState().runIds)}
              open={() => openView(vehicleAddress(id, source.getState().runIds))}
              className="vehicle-link"
            >
              In detail<span className="vh">: {code}</span>
            </PageLink>
          )}
        />
      );
    }

    if (address.kind === 'invalid') {
      return (
        <Page head={<TechnicianHead />}>
          <section className="state-panel" role="alert">
            <h1>The address is not a run</h1>
            <p>
              Use three different run ids or one session id in the address, or compare 50%
              conditions in a new run.
            </p>
            <button
              type="button"
              className="btn btn-primary"
              disabled={creating}
              onClick={() => void newRun()}
            >
              Compare 50% Conditions
            </button>
          </section>
        </Page>
      );
    }

    if (address.kind === 'run' || address.kind === 'vehicle') {
      return (
        <Page head={<TechnicianHead />}>
          <Loading title="Loading the live comparison…" />
        </Page>
      );
    }

    if (address.kind === 'history') {
      const { cursor } = address;
      return (
        <HistoryView
          cursor={cursor}
          newer={cursor === null ? undefined : newerOf.current.get(cursor)}
          onOpen={(search, older) => {
            const next = readRunAddress(search);
            if (older && next.kind === 'history' && next.cursor !== null)
              newerOf.current.set(next.cursor, cursor);
            openView(search);
          }}
        />
      );
    }

    return <OverviewView creating={creating} onCompare={() => void newRun()} onOpen={openView} />;
  }

  const here =
    source === null && address.kind === 'none'
      ? 'overview'
      : address.kind === 'history'
        ? 'history'
        : null;
  return (
    <TechnicianPlaceContext value={{ view: here, open: openView }}>{view()}</TechnicianPlaceContext>
  );
}

const root = typeof document === 'undefined' ? null : document.getElementById('root');
if (root !== null) {
  createRoot(root).render(
    <StrictMode>
      <LiveApp />
    </StrictMode>,
  );
}
