import { createContext, useContext, type ReactNode } from 'react';
import { Head } from '@/frame';

/** Which view the technician's document shows, and how it changes to another one. */
export interface TechnicianPlace {
  view: 'overview' | 'history' | null;
  open: (search: string) => void;
}
// Marked as pure, so that nothing of it stays in the recorded page, which has no links.
export const TechnicianPlaceContext = /* @__PURE__ */ createContext<TechnicianPlace | null>(null);

/** The head of every view of the technician.  The lab is a document of its own. */
export function TechnicianHead({ mark, notice }: { mark?: string; notice?: string }) {
  const place = useContext(TechnicianPlaceContext);
  const view = (name: 'overview' | 'history', text: string, search: string) => ({
    to: `live.html${search}`,
    text,
    here: place?.view === name,
    open: place === null ? undefined : () => place.open(search),
  });
  return (
    <Head
      mark={mark}
      notice={notice}
      links={[
        view('overview', 'Overview', ''),
        view('history', 'History', '?view=history'),
        { to: 'lab.html', text: 'Lab' },
      ]}
    />
  );
}

/** A page with the head and the whole width, for tables. */
export function TechnicianPage({ children }: { children: ReactNode }) {
  return (
    <div className="app-shell">
      <a className="skip-link" href="#content">
        Skip to the content
      </a>
      <TechnicianHead />
      <main id="content" className="vehicle-page" tabIndex={-1}>
        {children}
      </main>
    </div>
  );
}
