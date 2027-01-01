import type { ReactNode } from 'react';
import { MARK, NOTICE } from './words';

export interface HeadLink {
  to: string;
  text: string;
  /** The link leads to what is shown now. */
  here?: boolean;
  /** Another view of the same document: changes it in this window.  Without it, an ordinary link. */
  open?: () => void;
}

/** A link that may change the view in this window; every other use of it is left to the browser. */
export function PageLink({
  to,
  open,
  className,
  here = false,
  children,
}: {
  to: string;
  open?: () => void;
  className?: string;
  here?: boolean;
  children: ReactNode;
}) {
  return (
    <a
      href={to}
      className={className}
      aria-current={here ? 'page' : undefined}
      onClick={(event) => {
        if (open === undefined || event.button !== 0) return;
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        open();
      }}
    >
      {children}
    </a>
  );
}

/** The head of every page: the name, the notice about synthetic data and the links. */
export function Head({
  links,
  mark = MARK,
  notice = NOTICE,
}: {
  links: readonly HeadLink[];
  mark?: string;
  notice?: string;
}) {
  return (
    <div className="site-header">
      <header className="topbar">
        <div className="topbar-inner">
          <div className="brand">
            <span>OTA Diagnostic Simulator</span>
            <span className="recorded-mark">{mark}</span>
          </div>
          <nav className="head-links" aria-label="Main">
            {links.map(({ to, text, here, open }) => (
              <PageLink key={text} to={to} here={here} open={open}>
                {text}
              </PageLink>
            ))}
          </nav>
        </div>
      </header>
      <p className="data-notice">{notice}</p>
    </div>
  );
}

/** A page with the head and one column of content. */
export function Page({ head, children }: { head: ReactNode; children: ReactNode }) {
  return (
    <div className="app-shell">
      {head}
      <main className="live-main">{children}</main>
    </div>
  );
}
