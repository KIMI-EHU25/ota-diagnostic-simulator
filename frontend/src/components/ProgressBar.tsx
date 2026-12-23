interface ProgressBarProps {
  kind: 'received' | 'owner';
  value: number;
  marker?: number;
  hatched?: boolean;
}

function bound(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.min(100, Math.max(0, value));
}

/**
 * A bar is a supporting shape: the value and unit are always written next to it.
 * The marker is the owner display shown against received progress.
 */
export function ProgressBar({ kind, value, marker, hatched = false }: ProgressBarProps) {
  return (
    <div
      className={`progress-bar progress-${kind}${hatched ? ' progress-hatched' : ''}`}
      aria-hidden="true"
    >
      <span className="progress-fill" style={{ width: `${bound(value)}%` }} />
      {marker !== undefined && (
        <span className="progress-marker" style={{ left: `calc(${bound(marker)}% - 1px)` }} />
      )}
    </div>
  );
}
