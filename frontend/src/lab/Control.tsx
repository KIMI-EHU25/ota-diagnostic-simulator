import { useCallback, useEffect, useRef, useState } from 'react';
import { Failed, Loading, Offline } from '@/frame';
import { formatClock, formatSecondsValue, trimDecimal } from '@/format';
import { labApi, SPEEDS, type Command, type RunnerState, type Session, type Speed } from './api';
import { ignoreGone } from './Form';
import type { Refused } from './make';
import { RunningSessions } from './RunningSessions';
import { refusalWords } from './words';

const STATES: Readonly<Record<RunnerState, string>> = {
  CREATED: 'Made, not started',
  RUNNING: 'Running',
  OPERATOR_PAUSED: 'Paused',
  RESTART_PAUSED: 'Paused by an interruption',
  FINISHED: 'Ended',
  CANCELLED: 'Cancelled',
};
const PAUSES: Readonly<Record<string, string>> = {
  OPERATOR: 'A person paused it.',
  BARRIER: 'It waits at the shared stop of its comparison.',
  BACKEND_RESTART: 'The backend was started again. Nothing goes on by itself: press Resume.',
  DATABASE_LOST: 'The database was away. Nothing goes on by itself: press Resume.',
  SESSION_ERROR: 'An error in this session stopped it. Resume tries again from the last second.',
  STATE_UNREADABLE: 'Its stored state cannot be read. It can only be cancelled.',
};

type Action = Command | 'speed';
const BUTTONS: readonly [Command, string][] = [
  ['start', 'Start'],
  ['pause', 'Pause'],
  ['resume', 'Resume'],
  ['cancel', 'Cancel for good'],
];
/** The state in words; also the list of the sessions uses them. */
export const stateWord = (state: RunnerState): string => STATES[state] ?? state;
export const isOver = (state: RunnerState) => state === 'FINISHED' || state === 'CANCELLED';

/** Why this command is not possible now, or null.  The server has the last word. */
export function whyNot(action: Action, state: RunnerState): string | null {
  if (state === 'FINISHED') return 'It has ended.';
  if (state === 'CANCELLED') return 'It was cancelled.';
  const paused = state === 'OPERATOR_PAUSED' || state === 'RESTART_PAUSED';
  if (action === 'start' && state !== 'CREATED')
    return paused ? 'It has begun; Resume goes on.' : 'It is running.';
  if (action === 'pause' && state !== 'RUNNING')
    return paused ? 'It is paused.' : 'It has not begun.';
  if (action === 'resume' && !paused)
    return state === 'RUNNING' ? 'It is running.' : 'It has not begun; press Start.';
  return null;
}

const speedWord = (speed: Speed) => (speed === 'instant' ? 'instant' : `${speed}x`);

/** The control of one session.  It shows the state of the server and starts nothing itself. */
export function Control({ id }: { id: string }) {
  const [session, setSession] = useState<Session | null>(null);
  const [readAt, setReadAt] = useState<number | null>(null);
  /** The last read had no answer; what is shown is from `readAt`. */
  const [away, setAway] = useState(false);
  const [refusedRead, setRefusedRead] = useState<Refused | null>(null);
  const [busy, setBusy] = useState<Action | null>(null);
  const [said, setSaid] = useState<{ words: string; running: boolean } | null>(null);
  const page = useRef(new AbortController());
  const working = useRef(false);
  /** Counts what was asked for, so that an older answer never replaces a newer one. */
  const asked = useRef(0);
  const shown = useRef(0);

  const read = useCallback(async (): Promise<void> => {
    const number = (asked.current += 1);
    const answer = await labApi(page.current.signal).session(id);
    // An older answer never replaces a newer one.
    if (number < shown.current) return;
    shown.current = number;
    setAway(answer.kind === 'lost');
    setRefusedRead(answer.kind === 'refused' ? answer : null);
    if (answer.kind === 'ok') {
      setSession(answer.value);
      setReadAt(Date.now());
    }
  }, [id]);

  const state = session?.runner_state;
  const resting = state !== undefined && isOver(state) && !away;
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    let over = false;
    const turn = async (): Promise<void> => {
      clearTimeout(timer);
      if (document.visibilityState === 'visible') await read();
      if (!over && !resting) timer = setTimeout(next, state === 'RUNNING' ? 500 : 2_000);
    };
    const next = () => void turn().catch(ignoreGone);
    const back = (event: PageTransitionEvent) => {
      if (!event.persisted) return;
      page.current = new AbortController();
      working.current = false;
      setBusy(null);
      next();
    };
    const leave = () => page.current.abort();
    if (page.current.signal.aborted) page.current = new AbortController();
    next();
    document.addEventListener('visibilitychange', next);
    window.addEventListener('pagehide', leave);
    window.addEventListener('pageshow', back);
    return () => {
      over = true;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', next);
      window.removeEventListener('pagehide', leave);
      window.removeEventListener('pageshow', back);
    };
  }, [read, state, resting]);
  useEffect(() => () => page.current.abort(), []);

  async function send(action: Action, speed?: Speed): Promise<void> {
    if (working.current) return;
    working.current = true;
    setBusy(action);
    setSaid(null);
    const api = labApi(page.current.signal);
    const answer = await (action === 'speed' ? api.setSpeed(id, speed!) : api.command(id, action));
    working.current = false;
    setBusy(null);
    if (answer.kind === 'ok') {
      // Every read that was sent until now can have seen the state before the command.
      shown.current = asked.current += 1;
      setSession(answer.value);
      setReadAt(Date.now());
      setAway(false);
      return;
    }
    setSaid(
      answer.kind === 'lost'
        ? {
            words:
              'The answer did not come, so it is not known whether the command was carried out. The state above is read again; repeat the command if it is still needed.',
            running: false,
          }
        : { words: refusalWords(answer), running: answer.details.limit === 'live_sessions' },
    );
    await read();
  }

  if (session === null) {
    if (refusedRead !== null)
      return (
        <Failed
          title={
            refusedRead.status === 404
              ? 'There is no such session'
              : 'The session could not be read'
          }
          onRetry={() => void read().catch(ignoreGone)}
        >
          {refusalWords(refusedRead)}
        </Failed>
      );
    if (away) return <Offline onRetry={() => void read().catch(ignoreGone)} />;
    return <Loading title="Loading the session…" />;
  }

  const over = isOver(session.runner_state);
  const reason = (action: Action): string | null =>
    whyNot(action, session.runner_state) ??
    (away ? 'The backend does not answer.' : busy !== null ? 'Waiting for the answer…' : null);
  const measured = session.achieved_speed;
  const speedReason = reason('speed');
  return (
    <div className="lab">
      <div className="page-head">
        <h1>Control of {session.synthetic_code}</h1>
        <p className="sub">
          From {session.starting_version} to {session.target_version}. The session has the ID{' '}
          <code>{session.id}</code>.
        </p>
      </div>
      {away && (
        <div className="banner banner-error" role="alert">
          <b>
            The backend does not answer. The state is from{' '}
            {readAt === null ? 'before' : `${formatClock(readAt)}, clock time`}, and is read again
            by itself.
          </b>
        </div>
      )}
      <section className="lab-panel" aria-labelledby="state-heading">
        <h2 id="state-heading">State of the simulation</h2>
        <dl className="lab-state" data-runner={session.runner_state} data-away={away || undefined}>
          <div>
            <dt>State</dt>
            <dd role="status">
              <b>{stateWord(session.runner_state)}</b>
              {!over && session.pause_reason !== null && (
                <small>{PAUSES[session.pause_reason] ?? session.pause_reason}</small>
              )}
            </dd>
          </div>
          <div>
            <dt>Virtual time</dt>
            <dd>
              <b data-sim={session.sim_ms}>{formatSecondsValue(session.sim_ms)}</b>
              <small>since the start of the simulation</small>
            </dd>
          </div>
          <div>
            <dt>Requested speed</dt>
            <dd>
              <b>{speedWord(session.requested_speed)}</b>
            </dd>
          </div>
          <div>
            <dt>Measured speed</dt>
            <dd>
              <b>{measured === null ? 'None now' : `${trimDecimal(measured, 1)}x`}</b>
              <small>
                {measured !== null
                  ? 'over the last ten seconds on the clock'
                  : session.runner_state === 'RUNNING'
                    ? 'known after ten seconds on the clock'
                    : 'only while it runs'}
              </small>
            </dd>
          </div>
        </dl>
      </section>
      <section className="lab-panel" aria-labelledby="commands-heading">
        <h2 id="commands-heading">Commands</h2>
        <div className="commands">
          {BUTTONS.map(([action, name]) => (
            <div key={action}>
              <button
                type="button"
                className={action === 'start' ? 'btn btn-primary' : 'btn'}
                disabled={reason(action) !== null}
                aria-describedby={`${action}-why`}
                onClick={() => send(action).catch(ignoreGone)}
              >
                {name}
              </button>
              <p id={`${action}-why`} className="sub">
                {reason(action)}
              </p>
            </div>
          ))}
          <div>
            <label htmlFor="control-speed">Speed</label>
            <select
              id="control-speed"
              value={String(session.requested_speed)}
              disabled={speedReason !== null}
              aria-describedby="speed-why"
              onChange={(event) =>
                send(
                  'speed',
                  SPEEDS.find((one) => String(one) === event.target.value),
                ).catch(ignoreGone)
              }
            >
              {SPEEDS.map((one) => (
                <option key={one} value={String(one)}>
                  {speedWord(one)}
                </option>
              ))}
            </select>
            <p id="speed-why" className="sub">
              {speedReason}
            </p>
          </div>
        </div>
        {said !== null && (
          <div className="banner banner-error" role="alert">
            <div>
              <b>{said.words}</b>
              {said.running && <RunningSessions />}
            </div>
          </div>
        )}
      </section>
      <section className="lab-panel" aria-labelledby="ways-heading">
        <h2 id="ways-heading">Where to look</h2>
        <ul className="ways">
          <li>
            <a href={`live.html?session=${session.id}`}>The vehicle as the technician sees it</a>
          </li>
          <li>
            {over ? (
              <a href={`evaluation.html?session=${session.id}`}>
                Evaluation: the truth beside the diagnosis
              </a>
            ) : (
              <span className="sub">The evaluation opens when the session has ended.</span>
            )}
          </li>
          <li>
            <a href="lab.html">Another session</a>
          </li>
        </ul>
      </section>
    </div>
  );
}
