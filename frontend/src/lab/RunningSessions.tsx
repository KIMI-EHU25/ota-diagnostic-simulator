import { useEffect, useState } from 'react';
import { labApi, type Session } from './api';

/** The sessions that run now, each with the way to where it can be paused or cancelled. */
export function RunningSessions() {
  const [running, setRunning] = useState<readonly Session[] | null>(null);
  useEffect(() => {
    const page = new AbortController();
    const api = labApi(page.signal);
    const read = async () => {
      const found: Session[] = [];
      let cursor: string | null = null;
      do {
        const answer: Awaited<ReturnType<typeof api.sessions>> = await api.sessions(cursor);
        if (answer.kind !== 'ok') return;
        found.push(...answer.value.items.filter((one) => one.runner_state === 'RUNNING'));
        cursor = answer.value.next_cursor;
      } while (cursor !== null);
      setRunning(found);
    };
    read().catch(() => undefined);
    return () => page.abort();
  }, []);
  if (running === null || running.length === 0) return null;
  return (
    <>
      <p>Running now:</p>
      <ul className="running-list">
        {running.map((one) => (
          <li key={one.id}>
            <a href={`lab.html?session=${one.id}`}>{one.synthetic_code}</a>
          </li>
        ))}
      </ul>
    </>
  );
}
