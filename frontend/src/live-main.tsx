import { StrictMode, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './styles.css';
import { createLiveSource } from '@/source/live';
import type { LiveComparisonSource } from '@/source/live';
import { ComparisonPage } from '@/pages/ComparisonPage';
import { NewRunGate, readRunAddress, runAddress, type AddressRun } from '@/pages/live-runs';

const currentAddress = (): AddressRun =>
  typeof window === 'undefined' ? { kind: 'none' } : readRunAddress(window.location.search);

function addressKey(address: AddressRun): string {
  return address.kind === 'run' ? address.ids.join(',') : address.kind;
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
  const alive = useRef(true);

  function replaceAddress(next: AddressRun): void {
    sourceRef.current?.dispose();
    if (next.kind === 'run') {
      const opened = createLiveSource({ sessionIds: next.ids });
      sourceRef.current = opened;
      setSource(opened);
      void opened.startComparison();
    } else {
      sourceRef.current = null;
      setSource(null);
    }
    addressRef.current = next;
    setAddress(next);
  }

  useEffect(() => {
    alive.current = true;
    const first = initialSearch !== undefined ? readRunAddress(initialSearch) : currentAddress();
    if (first.kind === 'run') {
      const opened = createLiveSource({ sessionIds: first.ids });
      sourceRef.current = opened;
      setSource(opened);
      void opened.startComparison();
    }
    const onPop = () => {
      const next = currentAddress();
      if (addressKey(next) === addressKey(addressRef.current)) return;
      replaceAddress(next);
    };
    window.addEventListener('popstate', onPop);
    return () => {
      alive.current = false;
      window.removeEventListener('popstate', onPop);
      sourceRef.current?.dispose();
    };
    // initialSearch only sets the first render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function newRun(): Promise<void> {
    if (creating) return;
    setCreating(true);
    try {
      const result = await gate.current.run(async () => {
        if (sourceRef.current === null) {
          const made = createLiveSource();
          sourceRef.current = made;
          setSource(made);
        }
        return sourceRef.current.startComparison();
      });
      if (result === null || result.length !== 3 || !alive.current) return;
      const ids = result.map((item) => item.vehicleId);
      window.history.pushState({ run: ids }, '', `${window.location.pathname}${runAddress(ids)}`);
      addressRef.current = { kind: 'run', ids };
      setAddress({ kind: 'run', ids });
    } finally {
      setCreating(false);
    }
  }

  if (address.kind === 'invalid') {
    return (
      <main className="app-shell">
        <section className="state-panel" role="alert">
          <h1>The address is not a run</h1>
          <p>Use three different run ids in the address, or compare 50% conditions in a new run.</p>
          <button
            type="button"
            className="btn btn-primary"
            disabled={creating}
            onClick={() => void newRun()}
          >
            Compare 50% Conditions
          </button>
        </section>
      </main>
    );
  }

  if (source === null) {
    if (address.kind === 'none') {
      return (
        <main className="app-shell">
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
        </main>
      );
    }
    return (
      <main className="app-shell">
        <section className="state-panel" role="status">
          <h1>Loading the live comparison…</h1>
        </section>
      </main>
    );
  }

  return <ComparisonPage source={source} onNewRun={() => void newRun()} />;
}

const root = typeof document === 'undefined' ? null : document.getElementById('root');
if (root !== null) {
  createRoot(root).render(
    <StrictMode>
      <LiveApp />
    </StrictMode>,
  );
}
