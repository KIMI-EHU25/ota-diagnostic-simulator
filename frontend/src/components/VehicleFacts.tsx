/** The values of the last delivered report, each with its state and its time. */

import type { ReactNode } from 'react';
import type { DetailReading, StageEntry, VehicleDetail, VehicleView } from '@/contracts';
import type { Assessment } from '@/diagnosis';
import {
  formatAt,
  formatEta,
  formatMB,
  formatMbps,
  formatPercent,
  formatSecondsValue,
  formatStage,
} from '@/format';

/** What a value is, in a word and in a shape beside it: colour alone never says it. */
type State = DetailReading<unknown>['state'] | 'FIXED';
const MARKS: Record<State, string> = {
  CURRENT: '●',
  UNKNOWN: '?',
  NOT_APPLICABLE: '–',
  NOT_REPORTED: '○',
  FIXED: '■',
};

interface FactProps {
  name: string;
  title: string;
  state: State;
  value: string;
  note: ReactNode;
}

function Fact({ name, title, state, value, note }: FactProps) {
  return (
    <div className="fact" data-fact={name} data-state={state}>
      <dt>{title}</dt>
      <dd>
        <span className="fact-mark" aria-hidden="true">
          {MARKS[state]}
        </span>
        <span className="fact-value">{value}</span>
        <small>{note}</small>
      </dd>
    </div>
  );
}

const grouped = new Intl.NumberFormat('en-US');

export function VehicleFacts({
  vehicle,
  detail,
  assessment,
  t0SimMs,
}: {
  vehicle: VehicleView;
  detail: VehicleDetail;
  assessment: Assessment;
  t0SimMs: number;
}) {
  const { readings } = detail;
  const now = detail.evaluated_sim_ms;

  function row<T>(
    name: string,
    title: string,
    reading: DetailReading<T>,
    words: (value: T) => string,
    extra?: (value: T) => string,
  ): ReactNode {
    const at = (simMs: number) => formatAt(simMs, t0SimMs);
    switch (reading.state) {
      case 'CURRENT': {
        const more = extra === undefined ? '' : `${extra(reading.value)}, `;
        const age =
          detail.evidence_state === 'FINAL'
            ? `in the final report at ${at(reading.at_sim_ms)}`
            : `reported at ${at(reading.at_sim_ms)}, ${formatSecondsValue(now - reading.at_sim_ms)} old`;
        return (
          <Fact
            name={name}
            title={title}
            state="CURRENT"
            value={words(reading.value)}
            note={`${more}${age}`}
          />
        );
      }
      case 'UNKNOWN':
        return (
          <Fact
            name={name}
            title={title}
            state="UNKNOWN"
            value="Unknown now"
            note={
              reading.last === null
                ? 'nothing was reported yet'
                : `was ${words(reading.last.value)} at ${at(reading.last.at_sim_ms)}`
            }
          />
        );
      case 'NOT_REPORTED':
        return (
          <Fact
            name={name}
            title={title}
            state="NOT_REPORTED"
            value="Not reported"
            note="the last report leaves this value out"
          />
        );
      case 'NOT_APPLICABLE':
        return (
          <Fact
            name={name}
            title={title}
            state="NOT_APPLICABLE"
            value="Not applicable"
            note="this value has no meaning in the reported stage"
          />
        );
    }
  }

  const report = assessment.ageMs;
  const last = assessment.lastStage;
  const lastAt = last.state === 'current' ? last.at_sim_ms : (last.last?.at_sim_ms ?? null);
  // An estimate that is not there now was never a measured value, so it has no last one.
  const eta = readings.eta_ms;
  return (
    <dl className="facts">
      <Fact
        name="vehicle"
        title="Vehicle"
        state="FIXED"
        value={vehicle.synthetic_code}
        note={`synthetic, ${vehicle.profile}`}
      />
      {row('version', 'Reported version', readings.reported_version, String)}
      <Fact
        name="target"
        title="Target version"
        state="FIXED"
        value={vehicle.target_version}
        note={`set for this session, which began with ${vehicle.starting_version}`}
      />
      {row('stage', 'Reported stage', readings.stage, formatStage)}
      {row('connection', 'Connection', readings.connected, (value) =>
        value ? 'Connected' : 'Not connected',
      )}
      <Fact
        name="age"
        title="Age of the last report"
        state={report === null ? 'UNKNOWN' : 'CURRENT'}
        value={
          report === null
            ? 'No report yet'
            : assessment.terminal
              ? 'Final report'
              : formatSecondsValue(report)
        }
        note={
          lastAt === null
            ? 'nothing was reported yet'
            : assessment.terminal
              ? `at ${formatAt(lastAt, t0SimMs)}`
              : `received at ${formatAt(lastAt, t0SimMs)}`
        }
      />
      {row('received', 'Received progress', readings.received_progress_pct, formatPercent)}
      {row('displayed', 'Displayed progress', readings.owner_display_pct, formatPercent)}
      {row('bytes', 'Received data', readings.retained_bytes, (value) => {
        const size = vehicle.package_size_bytes;
        const whole = size === null ? '' : ` of ${formatMB(size)}`;
        return `${formatMB(value)}${whole} MB (${grouped.format(value)} bytes)`;
      })}
      {row(
        'throughput',
        'Throughput',
        readings.throughput_mbps,
        (value) => `${formatMbps(value)} Mbps`,
      )}
      {row('latency', 'Latency', readings.latency_ms, (value) => `${value} ms`)}
      {row('retries', 'Retries so far', readings.retries, String)}
      {row(
        'storage',
        'Free storage',
        readings.storage_available_bytes,
        (value) => `${formatMB(value)} MB`,
      )}
      {eta.state === 'UNKNOWN' ? (
        <Fact
          name="eta"
          title="Time left"
          state="UNKNOWN"
          value="No estimate now"
          note="it needs enough current reports of a running download"
        />
      ) : (
        row('eta', 'Time left', eta, formatEta, () => 'an estimate in virtual time')
      )}
    </dl>
  );
}

export function StageList({
  stages,
  complete,
  t0SimMs,
}: {
  stages: readonly StageEntry[];
  complete: boolean;
  t0SimMs: number;
}) {
  if (stages.length === 0) return <p className="muted">No stage was reported yet.</p>;
  return (
    <>
      <ol className="stages" aria-label="Reported stages">
        {stages.map((entry, index) => (
          <li
            key={`${entry.sim_ms} ${entry.stage}`}
            aria-current={complete && index === stages.length - 1 ? 'step' : undefined}
          >
            <b>{formatStage(entry.stage)}</b>
            <small>first reported at {formatAt(entry.sim_ms, t0SimMs)}</small>
          </li>
        ))}
      </ol>
      <p className="sub">
        A stage is listed when a report names it. One that began and ended between two reports, or
        while none arrived, is not in the list.
      </p>
    </>
  );
}
