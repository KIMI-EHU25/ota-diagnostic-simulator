import type { ConclusionKind } from '@/diagnosis';

/** Shape and word both carry state; colour only supports them. */
export function StatusIcon({ kind }: { kind: ConclusionKind }) {
  return (
    <svg
      className={`status-icon kind-${kind}`}
      viewBox="0 0 16 16"
      aria-hidden="true"
      focusable="false"
    >
      {kind === 'high' && (
        <>
          <path d="M8 1.5 15 14H1z" fill="currentColor" />
          <path d="M8 6v4" stroke="var(--panel)" strokeWidth="1.8" />
          <circle cx="8" cy="12" r="1" fill="var(--panel)" />
        </>
      )}
      {kind === 'med' && <path d="M8 1 15 8 8 15 1 8z" fill="currentColor" />}
      {kind === 'unk' && (
        <>
          <rect
            x="1.5"
            y="1.5"
            width="13"
            height="13"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.6"
            strokeDasharray="3 2"
          />
          <path d="M4 12 12 4M4 8 8 4M8 12l4-4" stroke="currentColor" strokeWidth="1.3" />
        </>
      )}
      {kind === 'ok' && (
        <>
          <circle cx="8" cy="8" r="7" fill="currentColor" />
          <path d="M4.6 8.2 7 10.6l4.4-5" fill="none" stroke="var(--panel)" strokeWidth="1.9" />
        </>
      )}
      {kind === 'failed' && (
        <>
          <path d="M5 1h6l4 4v6l-4 4H5l-4-4V5z" fill="currentColor" />
          <path d="m5.2 5.2 5.6 5.6m0-5.6-5.6 5.6" stroke="var(--panel)" strokeWidth="1.9" />
        </>
      )}
      {kind === 'none' && (
        <circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" strokeWidth="1.6" />
      )}
    </svg>
  );
}
