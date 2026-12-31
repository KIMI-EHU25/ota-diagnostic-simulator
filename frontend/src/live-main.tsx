import { StrictMode, useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import './styles.css';
import './vehicle.css';
import { createLiveSource } from '@/source/live';
import type { LiveComparisonSource } from '@/source/live';
import { LIVE_WORDS } from '@/source/words';
import { ComparisonPage } from '@/pages/ComparisonPage';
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
  return address.kind === 'run' ? address.ids.join(',') : address.kind;
}

/** A link that changes the view in this window; every other use of it is left to the browser. */
function ViewLink({
  to,
  open,
  className,
  children,
}: {
  to: string;
  open: (search: string) => void;
  className?: string;
  children: ReactNode;
}) {
  return (
    <a
      href={to}
      className={className}
      onClick={(event) => {
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)
          return;
        event.preventDefault();
        open(to);
      }}
    >
      {children}
    </a>
  );
}

function LiveShell({ children }: { children: ReactNode }) {
  return (
    <div className="app-shell">
      <div className="site-header">
        <header className="topbar">
          <div className="topbar-inner">
            <div className="brand">
              <span>OTA Diagnostic Simulator</span>
              <span className="recorded-mark">{LIVE_WORDS.mark}</span>
            </div>
          </div>
        </header>
        <p className="data-notice">{LIVE_WORDS.notice}</p>
      </div>
      <main className="live-main">{children}</main>
    </div>
  );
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

  /** From the comparison to one vehicle and back: another view, and the old source is closed. */
  function openView(search: string): void {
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

  if (source !== null && address.kind === 'vehicle') {
    return (
      <VehiclePage
        source={source}
        back={
          <ViewLink to={address.run === null ? '?' : runAddress(address.run)} open={openView}>
            {address.run === null ? 'To the live comparison' : 'Back to the comparison'}
          </ViewLink>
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
          <ViewLink
            to={vehicleAddress(id, source.getState().runIds)}
            open={openView}
            className="vehicle-link"
          >
            In detail<span className="vh">: {code}</span>
          </ViewLink>
        )}
      />
    );
  }

  if (address.kind === 'invalid') {
    return (
      <LiveShell>
        <section className="state-panel" role="alert">
          <h1>The address is not a run</h1>
          <p>
            Use three different run ids or one session id in the address, or compare 50% conditions
            in a new run.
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
      </LiveShell>
    );
  }

  if (address.kind === 'run' || address.kind === 'vehicle') {
    return (
      <LiveShell>
        <section className="state-panel" role="status">
          <h1>Loading the live comparison…</h1>
        </section>
      </LiveShell>
    );
  }

  return (
    <LiveShell>
      <section className="state-panel">
        <h1>Live comparison of three synthetic vehicles</h1>
        <p>
          A local live simulation with synthetic data, run against the backend on this computer.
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
    </LiveShell>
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
