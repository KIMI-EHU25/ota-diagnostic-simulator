import type { SourceState } from '@/source';
import { formatT } from '@/format';

export interface DockActions {
  play: () => void;
  pause: () => void;
  seek: (positionMs: number) => void;
  seekToEnd: () => void;
  setSpeed: (multiplier: number) => void;
  restart: () => void;
  changeOrder: () => void;
}

interface TransportDockProps {
  state: SourceState;
  actions: DockActions;
  canChangeOrder: boolean;
  orderLabel: string | null;
  onNewRun?: () => void;
}

function sameCheckpoint(positionMs: number, checkpointMs: number | null): boolean {
  if (checkpointMs === null) return false;
  return Math.abs(positionMs - checkpointMs) < 1;
}

export function TransportDock({
  state,
  actions,
  canChangeOrder,
  orderLabel,
  onNewRun,
}: TransportDockProps) {
  const ready = state.status === 'ready';
  // Without the live connection the shown state may be old: the source reads it, then decides.
  const old = state.link === 'elsewhere';
  const canPlay = ready && !state.ended && (state.paused || state.hasUnstarted === true || old);
  const canPause = ready && !state.ended && (!state.paused || old);
  const canSpeed = ready && !state.ended && state.capabilities.speeds.length > 0;
  const canSeek = ready && state.capabilities.seek;
  const words = state.words;
  const statusName = state.ended
    ? words.endedWord
    : state.paused
      ? words.pausedWord
      : words.playingWord;
  const times = state.vehicles.map((vehicle) => ({
    code: vehicle.vehicle.synthetic_code,
    position: state.vehiclePositionMs[vehicle.vehicle.synthetic_code],
  }));
  const shared = state.positionMs;

  return (
    <footer className="dock" aria-label={words.dockLabel}>
      <div className="dock-state">
        <b>{statusName}</b>
        <small>
          {state.timeOriginSimMs === null ? (
            words.downloadNotStarted
          ) : shared !== null ? (
            <>
              t = {formatT(shared, 0)} · virtual time · {state.speed}x
            </>
          ) : (
            <>
              {(() => {
                const known = times
                  .map((item) => item.position)
                  .filter((p): p is number => p !== null && p !== undefined);
                if (known.length === 0) return words.downloadNotStarted;
                const low = Math.min(...known);
                const high = Math.max(...known);
                return low === high
                  ? `t = ${formatT(low, 0)}`
                  : `t = ${formatT(low, 0)} to ${formatT(high, 0)}`;
              })()}{' '}
              · virtual time · {state.speed}x
            </>
          )}
        </small>
      </div>
      <div className="dock-controls">
        <button
          type="button"
          className="dock-btn dock-primary"
          onClick={actions.play}
          disabled={!canPlay}
        >
          Play
        </button>
        <button type="button" className="dock-btn" onClick={actions.pause} disabled={!canPause}>
          Pause
        </button>
        {state.capabilities.speeds.length > 0 && (
          <span className="dock-speeds" role="group" aria-label="Playback speed">
            {state.capabilities.speeds.map((speed) => (
              <button
                key={speed}
                type="button"
                className="dock-btn dock-small"
                aria-pressed={state.speed === speed}
                disabled={!canSpeed}
                onClick={() => actions.setSpeed(speed)}
              >
                {speed}x
              </button>
            ))}
          </span>
        )}
        {state.capabilities.checkpoints.length > 0 && (
          <span className="dock-checkpoints" role="group" aria-label="Checkpoints">
            {state.capabilities.checkpoints.map((checkpoint) => {
              const atEnd = checkpoint.positionMs === null;
              const current = atEnd
                ? state.ended
                : state.positionMs !== null &&
                  sameCheckpoint(state.positionMs, checkpoint.positionMs);
              return (
                <button
                  key={checkpoint.id}
                  type="button"
                  className="dock-btn dock-small"
                  aria-pressed={current}
                  disabled={!canSeek}
                  onClick={() =>
                    checkpoint.positionMs === null
                      ? actions.seekToEnd()
                      : actions.seek(checkpoint.positionMs)
                  }
                >
                  {checkpoint.label}
                </button>
              );
            })}
          </span>
        )}
        {onNewRun !== undefined && (
          <button type="button" className="dock-btn" onClick={onNewRun}>
            Compare 50% Conditions
          </button>
        )}
        {canChangeOrder && (
          <button type="button" className="dock-btn" onClick={actions.changeOrder}>
            Change order{orderLabel ? ` (${orderLabel})` : ''}
          </button>
        )}
        {state.ended && state.capabilities.restart && (
          <button type="button" className="dock-btn" onClick={actions.restart} disabled={!ready}>
            Replay from start
          </button>
        )}
      </div>
    </footer>
  );
}
