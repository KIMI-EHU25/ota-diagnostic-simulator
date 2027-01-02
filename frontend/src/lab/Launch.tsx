import { useCallback, useEffect, useRef, useState } from 'react';
import { Failed, Loading } from '@/frame';
import { labApi } from './api';
import { ignoreGone } from './Form';
import {
  alone,
  makeSession,
  realTime,
  startIfNew,
  TARGET_VERSION,
  type Made,
  type Wanted,
} from './make';
import type { Session } from './api';
import { DEMO_PRESET, presetsOf } from './preview';
import { RunningSessions } from './RunningSessions';
import { refusalWords } from './words';

type Shown =
  | { kind: 'working'; words: string }
  | { kind: 'stopped'; words: string; running: boolean }
  /** Brought back by the browser: nobody has asked for a start now. */
  | { kind: 'asleep' };

/** True when the browser shows this address again because of Back or Forward. */
const cameBack = (): boolean =>
  (performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined)
    ?.type === 'back_forward';

/**
 * One demo session for one code, then the page of the vehicle in its place.  The words here say
 * nothing about what will happen to the vehicle: the next page is the technician's.
 */
export function Launch({ code }: { code: string }) {
  const [shown, setShown] = useState<Shown>(() =>
    cameBack() ? { kind: 'asleep' } : { kind: 'working', words: 'One moment…' },
  );
  const page = useRef(new AbortController());
  /** The same wish for every try of this page. */
  const wish = useRef<Wanted | null>(null);

  const launch = useCallback(async (): Promise<void> => {
    page.current.abort();
    page.current = new AbortController();
    const { signal } = page.current;
    const api = labApi(signal);
    const say = (words: string) => setShown({ kind: 'working', words });
    say('The session is being prepared.');
    const made = await alone(signal, async (): Promise<Made<Session>> => {
      const scenarios = await api.scenarios();
      if (scenarios.kind === 'lost') return { kind: 'away' };
      if (scenarios.kind === 'refused') return scenarios;
      const preset = presetsOf(scenarios.value.items).find((one) => one.slug === DEMO_PRESET);
      if (preset === undefined)
        return {
          kind: 'refused',
          status: 404,
          code: 'NO_PRESET',
          message: 'The backend has no presets. The step “seed” of the installation adds them.',
          details: {},
        };
      wish.current ??= {
        vehicle: { code },
        scenarioId: preset.scenario.id,
        target: TARGET_VERSION,
        seed: 42,
        speed: 60,
      };
      const session = await makeSession(wish.current, api, realTime(signal), () =>
        say('Something was sent before. Looking whether the session is there already.'),
      );
      return session.kind === 'ok' ? startIfNew(session.value, api) : session;
    });
    if (made.kind === 'ok') {
      location.replace(`live.html?session=${made.value.id}`);
      return;
    }
    setShown({
      kind: 'stopped',
      words:
        made.kind === 'away'
          ? 'The backend does not answer, so nobody knows how far the launch came.'
          : refusalWords(made),
      running: made.kind === 'refused' && made.details.limit === 'live_sessions',
    });
  }, [code]);

  useEffect(() => {
    if (!cameBack()) launch().catch(ignoreGone);
    const leave = () => page.current.abort();
    const back = (event: PageTransitionEvent) => {
      if (event.persisted) setShown({ kind: 'asleep' });
    };
    window.addEventListener('pagehide', leave);
    window.addEventListener('pageshow', back);
    return () => {
      window.removeEventListener('pagehide', leave);
      window.removeEventListener('pageshow', back);
      leave();
    };
  }, [launch]);

  const overview = (
    <a className="btn" href="live.html">
      Back to the overview
    </a>
  );
  if (shown.kind === 'working')
    return <Loading title="Launching the demo scenario…">{shown.words}</Loading>;
  if (shown.kind === 'asleep')
    return (
      <section className="state-panel" role="status">
        <h1>This launch did not come to its end</h1>
        <p>You came back to it, and nothing was started by that.</p>
        <button
          type="button"
          className="btn btn-primary"
          onClick={() => void launch().catch(ignoreGone)}
        >
          Go on with the launch
        </button>{' '}
        {overview}
      </section>
    );
  return (
    <Failed
      title="The demo scenario could not be launched"
      onRetry={() => void launch().catch(ignoreGone)}
      action={
        <>
          {' '}
          {overview}
          {shown.running && <RunningSessions />}
        </>
      }
    >
      {shown.words} A session that was made already is used again: “Try again” never makes a second
      one.
    </Failed>
  );
}
