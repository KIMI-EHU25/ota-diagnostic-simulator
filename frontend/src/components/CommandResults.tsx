import type { CommandResult } from '@/source';

function outcomeWord(outcome: string): string {
  if (outcome === 'done') return 'done';
  if (outcome === 'refused') return 'refused';
  if (outcome === 'waiting') return 'waits';
  return 'not confirmed';
}

export function CommandResults({
  results,
  vehicleSessionIds,
  command,
  onRepeat,
  onStartVehicle,
}: {
  results: CommandResult;
  vehicleSessionIds?: Readonly<Record<string, string>>;
  command?: string;
  onRepeat: () => void;
  onStartVehicle?: (vehicleId: string) => void;
}) {
  const names = new Map(
    Object.entries(vehicleSessionIds ?? {}).map(([code, id]) => [id, code] as const),
  );
  return (
    <section className="command-results" role="status" aria-live="polite">
      <ul>
        {results.map((result) => (
          <li key={result.vehicleId} data-outcome={result.outcome}>
            {command !== undefined && <>{command}: </>}
            <b>{names.get(result.vehicleId) ?? result.vehicleId}</b>: {outcomeWord(result.outcome)}
            {result.reason !== null && <> — {result.reason}</>}
            {result.outcome === 'not-confirmed' && (
              <button type="button" className="btn" onClick={onRepeat}>
                Repeat
              </button>
            )}
            {result.outcome === 'refused' &&
              command === 'Start' &&
              onStartVehicle !== undefined && (
                <button
                  type="button"
                  className="btn"
                  onClick={() => onStartVehicle(result.vehicleId)}
                >
                  Start this vehicle
                </button>
              )}
          </li>
        ))}
      </ul>
    </section>
  );
}
