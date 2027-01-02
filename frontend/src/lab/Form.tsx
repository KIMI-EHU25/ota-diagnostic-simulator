import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { Failed, Gone, Loading, Offline } from '@/frame';
import { formatAt } from '@/format';
import { labApi, SPEEDS, type Scenario, type Speed, type Vehicle } from './api';
import { neutralCode } from './address';
import { checkInputs, type Errors, type Inputs } from './inputs';
import { alone, makeSession, NEW_VEHICLE, realTime, TARGET_VERSION, type Wanted } from './make';
import { RunningSessions } from './RunningSessions';
import { clockTime, presetsOf, previewOf, type Preset, type Preview } from './preview';
import { fieldErrors, refusalWords } from './words';

const START: Omit<Inputs, 'preset'> = {
  recovery: false,
  seed: '42',
  vehicleId: null,
  target: TARGET_VERSION,
  speed: 60,
};

const speedWord = (speed: Speed) => (speed === 'instant' ? 'instant' : `${speed}x`);

/** One input with its name, its hint and what is wrong with it. */
function Field({
  id,
  label,
  hint,
  error,
  children,
}: {
  id: string;
  label: string;
  hint?: string;
  error?: string;
  children: (described: {
    id: string;
    'aria-describedby': string;
    'aria-invalid': boolean;
  }) => ReactNode;
}) {
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      {children({ id, 'aria-describedby': `${id}-says`, 'aria-invalid': error !== undefined })}
      <p id={`${id}-says`} className={error === undefined ? 'sub' : 'field-error'}>
        {error ?? hint}
      </p>
    </div>
  );
}

export function PreviewPanel({ preview, speed }: { preview: Preview; speed: Speed }) {
  const whole = preview.before + preview.end;
  const place = (at: number) => `${((at + preview.before) / whole) * 100}%`;
  return (
    <section className="lab-panel" aria-labelledby="preview-heading">
      <h2 id="preview-heading">Preview: what the simulation will do</h2>
      <p className="sub">
        Worked out from the preset. Nothing has been made. Virtual time, t counts from the start of
        the download. In clock time all of it takes {clockTime(preview, speed)}.
      </p>
      <div className="preview-line" aria-hidden="true">
        {preview.steps.map((step) => (
          <span
            key={`${step.kind} ${step.from} ${step.text}`}
            data-kind={step.kind}
            style={{
              left: place(step.from),
              width: `calc(${place(step.to ?? step.from)} - ${place(step.from)})`,
            }}
          />
        ))}
      </div>
      <ol className="preview-steps">
        {preview.steps.map((step) => (
          <li
            key={`${step.kind} ${step.from} ${step.text}`}
            data-kind={step.kind}
            data-from={step.from}
            data-to={step.to ?? undefined}
          >
            <b>
              {formatAt(step.from, 0)}
              {step.to !== null && ` to ${formatAt(step.to, 0).slice(4)}`}
            </b>
            <span>
              {step.kind === 'fault' && <em>Injected fault: </em>}
              {step.text}
            </span>
          </li>
        ))}
      </ol>
      {preview.incomplete && (
        <p>This preset also has settings that the preview does not describe.</p>
      )}
    </section>
  );
}

interface Loaded {
  presets: readonly Preset[];
  vehicles: readonly Vehicle[];
  more: string | null;
}
type Said = { words: string; running: boolean } | null;

/** Presets, inputs and a preview.  Only the button at the end makes something. */
export function Form() {
  const [loaded, setLoaded] = useState<Loaded | 'loading' | 'offline' | { refused: string }>(
    'loading',
  );
  const [inputs, setInputs] = useState<Inputs | null>(null);
  const [errors, setErrors] = useState<Errors>({});
  const [said, setSaid] = useState<Said>(null);
  const [making, setMaking] = useState<string | null>(null);
  const page = useRef(new AbortController());
  /** What was asked for; the same inputs again are the same wish, so that it is made once. */
  const wish = useRef<Wanted | null>(null);

  const load = useCallback(async () => {
    // What is there already stays while it is read again.
    setLoaded((now) => (typeof now === 'object' && 'presets' in now ? now : 'loading'));
    const api = labApi(page.current.signal);
    const [scenarios, vehicles] = await Promise.all([api.scenarios(), api.vehicles()]);
    for (const answer of [scenarios, vehicles]) {
      if (answer.kind === 'lost') return setLoaded('offline');
      if (answer.kind === 'refused') return setLoaded({ refused: refusalWords(answer) });
    }
    if (scenarios.kind !== 'ok' || vehicles.kind !== 'ok') return;
    const presets = presetsOf(scenarios.value.items as readonly Scenario[]);
    setLoaded({ presets, vehicles: vehicles.value.items, more: vehicles.value.next_cursor });
    setInputs((now) => now ?? (presets.length > 0 ? { ...START, preset: presets[0].slug } : null));
  }, []);

  useEffect(() => {
    const open = () => {
      page.current = new AbortController();
      load().catch(ignoreGone);
    };
    const leave = () => page.current.abort();
    // Out of the browser's memory of pages it comes back as it was left, and what was under
    // way then has ended.
    const shown = (event: PageTransitionEvent) => {
      if (!event.persisted) return;
      setMaking(null);
      open();
    };
    open();
    window.addEventListener('pagehide', leave);
    window.addEventListener('pageshow', shown);
    return () => {
      window.removeEventListener('pagehide', leave);
      window.removeEventListener('pageshow', shown);
      leave();
    };
  }, [load]);

  if (loaded === 'loading' && inputs === null)
    return <Loading title="Loading the lab…">The presets are being read from the backend.</Loading>;
  if (loaded === 'offline') return <Offline onRetry={() => void load().catch(ignoreGone)} />;
  if (typeof loaded === 'object' && 'refused' in loaded)
    return (
      <Failed title="The lab could not be loaded" onRetry={() => void load().catch(ignoreGone)}>
        {loaded.refused}
      </Failed>
    );
  if (inputs === null || (loaded !== 'loading' && loaded.presets.length === 0))
    return (
      <Failed title="No presets" onRetry={() => void load().catch(ignoreGone)}>
        The backend has none of the core presets. The step “seed” of the installation adds them.
      </Failed>
    );
  const { presets, vehicles, more } =
    loaded === 'loading' ? { presets: [], vehicles: [], more: null } : loaded;
  const preset = presets.find((one) => one.slug === inputs.preset) ?? presets.at(0);
  const scenario = (inputs.recovery ? preset?.recovery : null) ?? preset?.scenario;
  const vehicle = vehicles.find((one) => one.id === inputs.vehicleId);
  const startingVersion =
    inputs.vehicleId === null
      ? NEW_VEHICLE.last_confirmed_version
      : (vehicle?.last_confirmed_version ?? null);

  function change(part: Partial<Inputs>): void {
    const next = { ...inputs!, ...part };
    setInputs(next);
    // Another wish.  What the server said was about the one before.
    wish.current = null;
    setSaid(null);
    const known = vehicles.find((one) => one.id === next.vehicleId);
    const from =
      next.vehicleId === null
        ? NEW_VEHICLE.last_confirmed_version
        : (known?.last_confirmed_version ?? null);
    setErrors(checkInputs(next, from));
  }

  async function moreVehicles(): Promise<void> {
    if (loaded === 'loading' || typeof loaded !== 'object' || 'refused' in loaded) return;
    const next = await labApi(page.current.signal).vehicles(more);
    if (next.kind === 'ok')
      setLoaded({
        ...loaded,
        vehicles: [...vehicles, ...next.value.items],
        more: next.value.next_cursor,
      });
    else
      setSaid({
        words:
          next.kind === 'lost'
            ? 'The backend does not answer, so the other vehicles are not in the list.'
            : refusalWords(next),
        running: false,
      });
  }

  async function make(): Promise<void> {
    if (making !== null || scenario === undefined || inputs === null) return;
    const wrong = checkInputs(inputs, startingVersion);
    setErrors(wrong);
    const first = Object.keys(wrong).at(0);
    if (first !== undefined) {
      document.getElementById(first)?.focus();
      return;
    }
    wish.current ??= {
      vehicle: inputs.vehicleId === null ? { code: neutralCode() } : { id: inputs.vehicleId },
      scenarioId: scenario.id,
      target: inputs.target,
      seed: Number(inputs.seed),
      speed: inputs.speed,
    };
    const wanted = wish.current;
    const { signal } = page.current;
    setSaid(null);
    setMaking('Making the session…');
    const made = await alone(signal, () =>
      makeSession(wanted, labApi(signal), realTime(signal), () =>
        setMaking('An answer was lost. Looking whether the session is there…'),
      ),
    );
    if (made.kind === 'ok') {
      // Whoever comes back here and presses again wants another one.
      wish.current = null;
      location.assign(`lab.html?session=${made.value.id}`);
      return;
    }
    setMaking(null);
    if (made.kind === 'away')
      return setSaid({
        words:
          'The backend does not answer, so nobody knows whether the session was made. Press the button again with the same inputs: it looks first and does not make a second one.',
        running: false,
      });
    const fields = fieldErrors(made);
    setErrors({
      seed: fields['body.seed'],
      target: fields['body.target_version'],
      vehicle: fields['body.vehicle_id'],
    });
    setSaid({ words: refusalWords(made), running: made.details.limit === 'live_sessions' });
  }

  return (
    <div className="lab">
      <div className="page-head">
        <h1>Lab</h1>
        <p className="sub">
          Choose what the simulator does to a synthetic vehicle. The technician’s pages do not learn
          it: they get the ID of the session and nothing else.
        </p>
      </div>
      <form
        className="lab-panel lab-form"
        noValidate
        autoComplete="off"
        onSubmit={(event) => {
          event.preventDefault();
          make().catch(ignoreGone);
        }}
      >
        <fieldset className="presets">
          <legend>Preset</legend>
          {presets.map((one) => (
            <div key={one.slug}>
              <label>
                <input
                  type="radio"
                  name="preset"
                  checked={one === preset}
                  onChange={() => change({ preset: one.slug, recovery: false })}
                />
                {one.name}
              </label>
              {one.recovery !== null && (
                <label className="variant">
                  <input
                    type="checkbox"
                    checked={one === preset && inputs.recovery}
                    disabled={one !== preset}
                    onChange={(event) => change({ recovery: event.target.checked })}
                  />
                  with recovery: the reports come back
                  {one !== preset && <span className="sub"> (only with this preset)</span>}
                </label>
              )}
            </div>
          ))}
        </fieldset>
        <div className="fields">
          <Field
            id="vehicle"
            label="Vehicle"
            error={errors.vehicle}
            hint={
              inputs.vehicleId === null
                ? 'It gets a code of ten random characters, the same kind for every preset.'
                : `It has ${startingVersion ?? 'an unknown version'} now.`
            }
          >
            {(props) => (
              <select
                {...props}
                value={inputs.vehicleId ?? 'new'}
                onChange={(event) =>
                  change({ vehicleId: event.target.value === 'new' ? null : event.target.value })
                }
              >
                <option value="new">A new vehicle</option>
                {vehicles.map((one) => (
                  <option key={one.id} value={one.id}>
                    {one.synthetic_code} ({one.last_confirmed_version})
                  </option>
                ))}
              </select>
            )}
          </Field>
          {more !== null && (
            <button
              type="button"
              className="btn btn-small"
              onClick={() => moreVehicles().catch(ignoreGone)}
            >
              List more vehicles
            </button>
          )}
          <Field
            id="target"
            label="Target version"
            error={errors.target}
            hint={`The update goes from ${startingVersion ?? '…'} to this version.`}
          >
            {(props) => (
              <input
                {...props}
                type="text"
                spellCheck={false}
                value={inputs.target}
                onChange={(event) => change({ target: event.target.value })}
              />
            )}
          </Field>
          <Field
            id="seed"
            label="Seed"
            error={errors.seed}
            hint="A whole number. The same inputs with the same seed give the same simulation."
          >
            {(props) => (
              <input
                {...props}
                type="text"
                inputMode="numeric"
                value={inputs.seed}
                onChange={(event) => change({ seed: event.target.value.trim() })}
              />
            )}
          </Field>
          <Field id="speed" label="Speed" hint="Virtual seconds for each second on the clock.">
            {(props) => (
              <select
                {...props}
                value={String(inputs.speed)}
                onChange={(event) =>
                  change({ speed: SPEEDS.find((one) => String(one) === event.target.value) })
                }
              >
                {SPEEDS.map((one) => (
                  <option key={one} value={String(one)}>
                    {speedWord(one)}
                  </option>
                ))}
              </select>
            )}
          </Field>
        </div>
        <div className="lab-actions">
          <button type="submit" className="btn btn-primary" disabled={making !== null}>
            Make the session
          </button>
          <button
            type="button"
            className="btn"
            disabled={making !== null}
            onClick={() => {
              change({ ...START, preset: presets[0].slug });
              setErrors({});
            }}
          >
            Reset the inputs
          </button>
          <p className="sub" role="status">
            {making ?? 'It is made and waits; you start it on the next page.'}
          </p>
        </div>
        {said !== null && (
          <div className="banner banner-error" role="alert">
            <div>
              <b>{said.words}</b>
              {said.running && <RunningSessions />}
            </div>
          </div>
        )}
      </form>
      {scenario !== undefined && (
        <PreviewPanel preview={previewOf(scenario.config)} speed={inputs.speed} />
      )}
    </div>
  );
}

/** The page has been left, or the work was ended by it: there is nobody to tell. */
export function ignoreGone(error: unknown): void {
  if (!(error instanceof Gone)) throw error;
}
