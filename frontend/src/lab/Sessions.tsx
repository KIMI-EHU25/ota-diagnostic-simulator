import { useCallback, useEffect, useRef, useState } from 'react';
import { formatClock, formatSecondsValue } from '@/format';
import { labApi, type Session } from './api';
import { isOver, stateWord } from './Control';
import { ignoreGone } from './Form';
import { refusalWords } from './words';

/** So many at first, and so many more with each press. */
const STEP = 10;
/** More than this the server does not give at a time. */
const AT_MOST = 200;

interface Listed {
  rows: readonly Session[];
  /** Where the older ones begin, or null when there are none. */
  older: string | null;
  /** Clock time of the last read of all rows. */
  at: number;
}

function Rows({ rows }: { rows: readonly Session[] }) {
  return (
    <table className="lab-sessions">
      <caption className="vh">Stored sessions, the newest first</caption>
      <thead>
        <tr>
          <th scope="col">Vehicle</th>
          <th scope="col">State</th>
          <th scope="col">Virtual time</th>
          <th scope="col">Evaluation</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((one) => (
          <tr key={one.id} data-session={one.id}>
            <th scope="row">
              <a href={`lab.html?session=${one.id}`}>{one.synthetic_code}</a>
            </th>
            <td>{stateWord(one.runner_state)}</td>
            <td>{formatSecondsValue(one.sim_ms)}</td>
            <td>
              {isOver(one.runner_state) ? (
                <a href={`evaluation.html?session=${one.id}`}>
                  Evaluation<span className="vh"> of {one.synthetic_code}</span>
                </a>
              ) : (
                <span className="sub">After the end</span>
              )}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/**
 * The stored sessions, each with the way to its control.  The server does not say here which
 * preset a session has, and neither does this list.  It reads when it is opened or shown again
 * and when the person asks, and never by itself.
 */
export function Sessions() {
  const [list, setList] = useState<Listed | null>(null);
  const [trouble, setTrouble] = useState<string | null>(null);
  const page = useRef(new AbortController());
  /** Only the answer to the last question counts. */
  const asked = useRef(0);
  const wanted = useRef(STEP);
  const adding = useRef(false);

  const ask = useCallback(async (cursor: string | null, limit: number) => {
    const number = (asked.current += 1);
    const answer = await labApi(page.current.signal).sessions(cursor, limit);
    if (number !== asked.current) return null;
    setTrouble(
      answer.kind === 'ok'
        ? null
        : answer.kind === 'lost'
          ? 'The backend does not answer.'
          : refusalWords(answer),
    );
    return answer.kind === 'ok' ? answer.value : null;
  }, []);

  /** As many as are shown already, so that nothing disappears from under the person. */
  const read = useCallback(async (): Promise<void> => {
    const found = await ask(null, Math.min(wanted.current, AT_MOST));
    if (found !== null) setList({ rows: found.items, older: found.next_cursor, at: Date.now() });
  }, [ask]);

  async function more(from: Listed): Promise<void> {
    if (adding.current) return;
    adding.current = true;
    try {
      const found = await ask(from.older, STEP);
      if (found === null) return;
      const rows = [...from.rows, ...found.items];
      wanted.current = rows.length;
      setList({ ...from, rows, older: found.next_cursor });
    } finally {
      adding.current = false;
    }
  }

  useEffect(() => {
    const now = () => void read().catch(ignoreGone);
    const open = () => {
      page.current = new AbortController();
      now();
    };
    const seen = () => {
      if (document.visibilityState === 'visible') now();
    };
    const back = (event: PageTransitionEvent) => {
      if (event.persisted) open();
    };
    const leave = () => page.current.abort();
    open();
    document.addEventListener('visibilitychange', seen);
    window.addEventListener('pagehide', leave);
    window.addEventListener('pageshow', back);
    return () => {
      document.removeEventListener('visibilitychange', seen);
      window.removeEventListener('pagehide', leave);
      window.removeEventListener('pageshow', back);
      leave();
    };
  }, [read]);

  return (
    <section className="lab-panel" aria-labelledby="stored-heading">
      <h2 id="stored-heading">Sessions</h2>
      <p className="sub">
        The stored sessions, the newest first. A vehicle leads to the control of its session.
      </p>
      {list !== null && list.rows.length > 0 && <Rows rows={list.rows} />}
      {list !== null && list.rows.length === 0 && <p>No session has been made yet.</p>}
      <div className="lab-actions">
        {list !== null && list.older !== null && (
          <button type="button" className="btn" onClick={() => more(list).catch(ignoreGone)}>
            List more
          </button>
        )}
        <button type="button" className="btn" onClick={() => read().catch(ignoreGone)}>
          Read again
        </button>
        <p role="status" className={trouble === null ? 'sub' : 'field-error'}>
          {trouble !== null &&
            `${trouble} ${list === null ? 'So the sessions cannot be listed now.' : 'The list is an older one.'} `}
          {list !== null && `Read at ${formatClock(list.at)}, clock time.`}
          {list === null && trouble === null && 'The sessions are being read…'}
        </p>
      </div>
    </section>
  );
}
