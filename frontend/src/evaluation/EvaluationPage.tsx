import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { flushSync } from 'react-dom';
import { Failed, Gone, Head, Loading, Offline, Page, type Answer, type HeadLink } from '@/frame';
import { readReport, readSession, readTruth, type Report, type Session, type Truth } from './api';
import { compare } from './compare';

const LINKS: readonly HeadLink[] = [{ to: 'live.html', text: 'Overview' }];
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function readEvaluationAddress(search: string): string | null {
  const given = [...new URLSearchParams(search)];
  return given.length === 1 && given[0][0] === 'session' && UUID.test(given[0][1])
    ? given[0][1]
    : null;
}

const ignoreGone = (error: unknown): void => {
  if (!(error instanceof Gone)) throw error;
};

/** Why the truth is not shown, in words.  The token itself is never part of them. */
function refusalWords(answer: Exclude<Answer<unknown>, { kind: 'ok' }>): string {
  if (answer.kind === 'lost')
    return 'The backend does not answer. Type the token again when it is back: it is not kept.';
  // The server answers both with the same words, so that nobody can find out which it is.
  if (answer.status === 403)
    return 'The server refused. Either the token is wrong, or no token is set up on this server: then start the backend with OTA_EVALUATOR_TOKEN.';
  if (answer.status === 409) return 'The session has not ended, so the truth stays closed.';
  if (answer.status === 404) return 'There is no session with this address on this backend.';
  return answer.message;
}

type Result =
  | { kind: 'none' }
  | { kind: 'asking' }
  | { kind: 'refused'; words: string }
  | { kind: 'shown'; truth: Truth; report: Report };

/**
 * The truth of one ended session.  The token is read out of its field, sent in one header and
 * forgotten: it is in no state, no address and no store, and it is typed again for each look.
 */
function Evaluation({ session }: { session: Session }) {
  const [result, setResult] = useState<Result>({ kind: 'none' });
  const field = useRef<HTMLInputElement>(null);
  const page = useRef(new AbortController());
  useEffect(() => {
    page.current = new AbortController();
    return () => page.current.abort();
  }, []);

  async function look(): Promise<void> {
    const input = field.current!;
    const token = input.value;
    input.value = '';
    // Nothing of an earlier answer stays while another one is asked for.
    page.current.abort();
    page.current = new AbortController();
    const { signal } = page.current;
    if (token === '')
      return setResult({ kind: 'refused', words: 'Type the token of the evaluator first.' });
    if (!/^[\x21-\x7e]+$/.test(token))
      return setResult({
        kind: 'refused',
        words: 'A token has only letters, digits and signs of ASCII, without spaces.',
      });
    setResult({ kind: 'asking' });
    const truth = await readTruth(session.id, token, signal);
    if (truth.kind !== 'ok') return setResult({ kind: 'refused', words: refusalWords(truth) });
    const report = await readReport(session.id, signal);
    if (report.kind !== 'ok') return setResult({ kind: 'refused', words: refusalWords(report) });
    setResult({ kind: 'shown', truth: truth.value, report: report.value });
  }

  return (
    <div className="evaluation">
      <div className="page-head">
        <h1>Evaluation of {session.synthetic_code}</h1>
        <p className="sub">
          What really happened in this simulation, beside what the diagnostic engine said from the
          reports alone. The technician’s pages never show this.
        </p>
      </div>
      <div className="evaluation-panel token" role="group" aria-labelledby="token-heading">
        <h2 id="token-heading">Token of the evaluator</h2>
        <p className="sub" id="token-hint">
          It is sent once and not kept. When you leave this page, everything on it is cleared.
        </p>
        <div className="token-line">
          {/* No form and no name, and marked as a code for one use: nothing here is for the
              password memory of a browser or of an extension. */}
          <input
            ref={field}
            type="password"
            aria-labelledby="token-heading"
            aria-describedby="token-hint"
            autoComplete="one-time-code"
            data-1p-ignore=""
            data-lpignore="true"
            data-bwignore=""
            spellCheck={false}
            onKeyDown={(event) => {
              if (event.key === 'Enter') look().catch(ignoreGone);
            }}
          />
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => look().catch(ignoreGone)}
          >
            Show the truth
          </button>
        </div>
      </div>
      {result.kind === 'asking' && <p role="status">Asking the server…</p>}
      {result.kind === 'refused' && (
        <div className="banner banner-error" role="alert">
          <b>{result.words}</b>
        </div>
      )}
      {result.kind === 'shown' && <Beside truth={result.truth} report={result.report} />}
    </div>
  );
}

const Lines = ({ of }: { of: readonly string[] }) =>
  of.map((line) => <span key={line}>{line}</span>);

export function Beside({ truth, report }: { truth: Truth; report: Report }) {
  const { rows, stages, unknowable } = compare(truth, report);
  return (
    <div data-truth="">
      <section className="evaluation-panel" aria-labelledby="beside-heading">
        <h2 id="beside-heading">The truth beside the diagnosis</h2>
        <p className="sub">
          Preset “{truth.scenario_title}”, seed {truth.seed}. Virtual time; t counts from the start
          of the download.
        </p>
        <table className="beside">
          <thead>
            <tr>
              <td />
              <th scope="col">In truth</th>
              <th scope="col">What the engine said</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.question}>
                <th scope="row">{row.question}</th>
                <td data-side="In truth">
                  <Lines of={row.truth} />
                </td>
                <td data-side="What the engine said">
                  <Lines of={row.engine} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      <section className="evaluation-panel" aria-labelledby="unknowable-heading">
        <h2 id="unknowable-heading">What the engine could not know</h2>
        {unknowable.length === 0 ? (
          <p>Nothing of importance: every stage was reported, and no fault was injected.</p>
        ) : (
          <ul>
            {unknowable.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        )}
        {report.content.findings.length > 0 && (
          <>
            <h3>In the engine’s own words</h3>
            <ul>
              {report.content.findings.map((finding) => (
                <li key={finding.occurrence_id}>{finding.uncertainty}</li>
              ))}
            </ul>
          </>
        )}
      </section>
      <section className="evaluation-panel" aria-labelledby="stages-heading">
        <h2 id="stages-heading">Stages of the vehicle</h2>
        <table className="stages-table">
          <thead>
            <tr>
              <th scope="col">Stage</th>
              <th scope="col">Began in truth</th>
              <th scope="col">First reported</th>
            </tr>
          </thead>
          <tbody>
            {stages.map((one) => (
              <tr key={`${one.stage} ${one.truth}`}>
                <th scope="row">{one.stage}</th>
                <td>{one.truth}</td>
                <td>{one.reported ?? 'Never'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
    </div>
  );
}

const ENDED = ['FINISHED', 'CANCELLED'];

function OneSession({ id }: { id: string }) {
  const [answer, setAnswer] = useState<Answer<Session> | null>(null);
  const page = useRef(new AbortController());
  const read = useCallback(async () => {
    setAnswer(null);
    setAnswer(await readSession(id, page.current.signal));
  }, [id]);
  useEffect(() => {
    page.current = new AbortController();
    read().catch(ignoreGone);
    return () => page.current.abort();
  }, [read]);
  const again = () => void read().catch(ignoreGone);
  if (answer === null) return <Loading title="Loading the session…" />;
  if (answer.kind === 'lost') return <Offline onRetry={again} />;
  if (answer.kind === 'refused')
    return (
      <Failed
        title={answer.status === 404 ? 'There is no such session' : 'The session could not be read'}
        onRetry={again}
      >
        {refusalWords(answer)}
      </Failed>
    );
  if (!ENDED.includes(answer.value.runner_state))
    return (
      <section className="state-panel" role="status">
        <h1>The session has not ended</h1>
        <p>The truth stays closed until then, also for an evaluator.</p>
        <button type="button" className="btn" onClick={again}>
          Look again
        </button>
      </section>
    );
  return <Evaluation session={answer.value} />;
}

/** Everything below is thrown away when the page is left and when it comes back. */
function Forgetting({ children }: { children: ReactNode }) {
  const [time, setTime] = useState(0);
  const [left, setLeft] = useState(false);
  useEffect(() => {
    // At once, before the browser puts the page away as it is.
    const leave = () => flushSync(() => setLeft(true));
    const back = (event: PageTransitionEvent) => {
      if (!event.persisted) return;
      flushSync(() => {
        setTime((now) => now + 1);
        setLeft(false);
      });
    };
    window.addEventListener('pagehide', leave);
    window.addEventListener('pageshow', back);
    return () => {
      window.removeEventListener('pagehide', leave);
      window.removeEventListener('pageshow', back);
    };
  }, []);
  return left ? null : <div key={time}>{children}</div>;
}

export function EvaluationPage({ search }: { search: string }) {
  const id = readEvaluationAddress(search);
  return (
    <Page head={<Head links={LINKS} />}>
      {id === null ? (
        <Failed title="This is not an address of the evaluation">
          It needs the ID of one session. The lab has the link for a session that has ended.
        </Failed>
      ) : (
        <Forgetting>
          <OneSession id={id} />
        </Forgetting>
      )}
    </Page>
  );
}
