import type { ReactNode } from 'react';

/** One pattern each for the four states in which a page has nothing of its own to show. */

export function Loading({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <section className="state-panel" role="status">
      <h1>{title}</h1>
      {children !== undefined && <p>{children}</p>}
    </section>
  );
}

/** The answer came and there is nothing in it: not an error, and not a zero either. */
export function Empty({
  title,
  children,
  action,
}: {
  title: string;
  children?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <section className="state-panel" role="status">
      <h1>{title}</h1>
      {children !== undefined && <p>{children}</p>}
      {action}
    </section>
  );
}

/** Something was answered, and it was a refusal or could not be used. */
export function Failed({
  title,
  children,
  onRetry,
  action,
}: {
  title: string;
  children: ReactNode;
  onRetry?: () => void;
  action?: ReactNode;
}) {
  return (
    <section className="state-panel" role="alert">
      <h1>{title}</h1>
      <p>{children}</p>
      {onRetry !== undefined && (
        <button type="button" className="btn btn-primary" onClick={onRetry}>
          Try again
        </button>
      )}
      {action}
    </section>
  );
}

/** Nothing was answered: the page cannot say what is true now. */
export function Offline({ onRetry }: { onRetry?: () => void }) {
  return (
    <Failed title="No connection to the backend" onRetry={onRetry}>
      The backend on this computer does not answer, so nothing here can be current.
    </Failed>
  );
}
