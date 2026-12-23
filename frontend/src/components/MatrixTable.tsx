import type { CSSProperties, ReactNode } from 'react';
import type { FindingView, VehicleAtPosition } from '@/contracts';
import type { Assessment, ConclusionKind, KeyRow } from '@/diagnosis';
import { NO_CAUSE_NOTE, evidenceGradeWords } from '@/diagnosis';
import {
  comparedEntries,
  formatAt,
  formatEta,
  formatMB,
  formatMbps,
  formatPercent,
  formatSecondsValue,
  formatStage,
  humanizeIdentifier,
} from '@/format';
import { ProgressBar } from './ProgressBar';
import { StatusIcon } from './StatusIcon';
import { TraceChart } from './TraceChart';

export interface VehicleEntry {
  vehicle: VehicleAtPosition;
  assessment: Assessment;
}

interface MatrixTableProps {
  entries: readonly VehicleEntry[];
  positionMs: number;
  axisMaxMs: number;
  t0SimMs: number;
  rulesOpen: boolean;
  onToggleRules: () => void;
  provenance: { policyVersion: string; policyHash: string; engineVersion: string } | null;
}

type RowKey =
  | 'conclusion'
  | KeyRow
  | 'trace'
  | 'next'
  | 'tell'
  | 'rule'
  | 'evidence'
  | 'history'
  | 'uncertainty'
  | 'summary';

const UNKNOWN_ROWS: ReadonlySet<RowKey> = new Set(['owner', 'received', 'moving', 'age', 'last']);

const PHASE_WORDS: Record<string, string> = {
  FINDING_OPENED: 'Opened',
  FINDING_SUSPENDED: 'Suspended',
  FINDING_RESUMED: 'Resumed',
  FINDING_RECOVERED: 'Recovered',
  FINDING_ENDED_UNRESOLVED: 'Ended unresolved',
};

function tint(kind: ConclusionKind): string {
  if (kind === 'failed') return 'high';
  if (kind === 'ok') return 'ok';
  if (kind === 'unk') return 'unk';
  if (kind === 'med') return 'med';
  if (kind === 'high') return 'high';
  return 'none';
}

function keyClass(assessment: Assessment, row: RowKey): string {
  if (assessment.conclusion.key !== row) return '';
  return ` key key-${tint(assessment.conclusion.kind)}`;
}

function unknownClass(assessment: Assessment, row: RowKey): string {
  return assessment.unknown && UNKNOWN_ROWS.has(row) ? ' is-unknown' : '';
}

function keyMark(assessment: Assessment, row: RowKey): ReactNode {
  return assessment.conclusion.key === row ? <span className="ke">Key evidence</span> : null;
}

function NoReport() {
  return <span className="muted">No report yet</span>;
}

function renderOwner(entry: VehicleEntry, t0: number): ReactNode {
  const { assessment } = entry;
  if (!assessment.hasReport) return <NoReport />;
  const reading = assessment.ownerDisplay;
  if (reading.state === 'unknown') {
    const last = reading.last;
    return (
      <>
        <div className="two">
          <span className="val">Unknown now</span>
          <small>
            {last
              ? `was ${formatPercent(last.value)} at ${formatAt(last.at_sim_ms, t0)} (last known)`
              : 'no last report'}
          </small>
        </div>
        <ProgressBar kind="owner" value={last?.value ?? 0} hatched />
      </>
    );
  }
  return (
    <>
      <div className="two">
        <span className="val">{formatPercent(reading.value)}</span>
      </div>
      <ProgressBar kind="owner" value={reading.value} />
    </>
  );
}

function renderReceived(entry: VehicleEntry, t0: number): ReactNode {
  const { assessment } = entry;
  if (!assessment.hasReport) return <NoReport />;
  const reading = assessment.receivedProgress;
  const owner = assessment.ownerDisplay;
  const ownerValue = owner.state === 'current' ? owner.value : (owner.last?.value ?? 0);
  if (reading.state === 'unknown') {
    const last = reading.last;
    return (
      <>
        <div className="two">
          <span className="val">Unknown now</span>
          <small>
            {last
              ? `was ${formatPercent(last.value.progress_pct)}, ${formatMB(last.value.retained_bytes)} MB at ${formatAt(last.at_sim_ms, t0)}`
              : 'no last report'}
          </small>
        </div>
        <ProgressBar
          kind="received"
          value={last?.value.progress_pct ?? 0}
          marker={ownerValue}
          hatched
        />
      </>
    );
  }
  return (
    <>
      <div className="two">
        <span className="val">{formatPercent(reading.value.progress_pct)}</span>
        <small>
          {formatMB(reading.value.retained_bytes)} of {formatMB(reading.value.package_size_bytes)}{' '}
          MB
        </small>
      </div>
      <ProgressBar kind="received" value={reading.value.progress_pct} marker={ownerValue} />
    </>
  );
}

function renderMoving(entry: VehicleEntry, t0: number): ReactNode {
  const { assessment } = entry;
  if (!assessment.hasReport) return <NoReport />;
  const reading = assessment.throughput;
  if (reading.state === 'unknown') {
    return (
      <>
        <div className="two">
          <span className="val">Unknown now</span>
          <small>
            {reading.last
              ? `was ${formatMbps(reading.last.value)} Mbps at ${formatAt(reading.last.at_sim_ms, t0)}`
              : 'no last report'}
          </small>
        </div>
      </>
    );
  }
  if (assessment.terminal) {
    return <span className="val">Update ended</span>;
  }
  const latest = entry.vehicle.latest_report;
  let note = 'No time estimate';
  if (assessment.etaMs !== null) note = formatEta(assessment.etaMs);
  else if (latest && latest.reported_stage !== 'DOWNLOADING') note = 'Download finished';
  return (
    <>
      <div className="two">
        <span className="val">{formatMbps(reading.value)} Mbps</span>
        <small>{note}</small>
      </div>
    </>
  );
}

function renderAge(entry: VehicleEntry, t0: number): ReactNode {
  const { assessment } = entry;
  const report = entry.vehicle.latest_report;
  if (!assessment.hasReport || !report) return <NoReport />;
  if (assessment.terminal) {
    return (
      <>
        <div className="two">
          <span className="val">Final report</span>
          <small>at {formatAt(report.source_sim_ms, t0)}</small>
        </div>
      </>
    );
  }
  return (
    <>
      <div className="two">
        <span className="val">{formatSecondsValue(assessment.ageMs ?? 0)}</span>
        <small>Received at {formatAt(report.source_sim_ms, t0)}</small>
      </div>
    </>
  );
}

function renderLast(entry: VehicleEntry, t0: number): ReactNode {
  const { assessment } = entry;
  if (!assessment.hasReport) return <NoReport />;
  const reading = assessment.lastStage;
  if (reading.state === 'unknown') {
    return (
      <>
        <div className="two">
          <span className="val">Unknown now</span>
          <small>
            {reading.last
              ? `was ${formatStage(reading.last.value.reported_stage)} at ${formatAt(reading.last.at_sim_ms, t0)}`
              : 'no last report'}
          </small>
        </div>
      </>
    );
  }
  const value = reading.value;
  let note: string | null = value.connected ? 'Connected' : 'Not connected';
  if (value.failure_code) note = value.failure_code;
  else if (value.terminal_report) note = `Version ${value.reported_version}`;
  return (
    <>
      <div className="two">
        <span className="val">{formatStage(value.reported_stage)}</span>
        <small>{note}</small>
      </div>
    </>
  );
}

function nextCheck(entry: VehicleEntry): string {
  const { assessment } = entry;
  const finding = assessment.conclusion.finding;
  if (assessment.conclusion.kind === 'ok') {
    return 'Nothing for this update. The finding recovered before the end.';
  }
  if (assessment.conclusion.kind === 'none' && finding?.resolution === 'RECOVERED') {
    return 'The finding recovered. No further check is suggested for it.';
  }
  if (finding) return finding.suggested_next_check;
  return 'No check suggested.';
}

function findingForDetails(entry: VehicleEntry): FindingView | null {
  return entry.assessment.finding;
}

function evidenceList(finding: FindingView, t0: number): ReactNode {
  const entries = comparedEntries(finding.compared_values, t0);
  if (entries.length === 0) return <span className="muted">No compared values reported.</span>;
  return (
    <dl className="evidence-list">
      {entries.map((item) => (
        <div key={item.key}>
          <dt>{item.label}</dt>
          <dd>{item.value}</dd>
        </div>
      ))}
    </dl>
  );
}

function historyList(finding: FindingView, t0: number): ReactNode {
  if (finding.evidence_history.length === 0) {
    return <span className="muted">No finding event recorded yet.</span>;
  }
  return (
    <ol className="history-list">
      {finding.evidence_history.map((event, index) => (
        <li key={`${event.phase}-${event.sim_ms}-${index}`}>
          <b>{PHASE_WORDS[event.phase] ?? humanizeIdentifier(event.phase)}</b> at{' '}
          {formatAt(event.sim_ms, t0)}
          {event.reason ? ` — ${event.reason}` : ''}
        </li>
      ))}
    </ol>
  );
}

function ruleCell(entry: VehicleEntry, t0: number): ReactNode {
  const finding = findingForDetails(entry);
  if (!finding) return <span className="muted">No rule was met at this position.</span>;
  return (
    <>
      <p>{finding.threshold}</p>
      <small>
        {finding.code} · {humanizeIdentifier(finding.classification)} ·{' '}
        {evidenceGradeWords(finding.evidence_grade)} · detected at{' '}
        {formatAt(finding.detected_sim_ms, t0)}
      </small>
    </>
  );
}

function uncertaintyCell(entry: VehicleEntry): ReactNode {
  const finding = findingForDetails(entry);
  if (!finding) return <span className="muted">No finding is open at this position.</span>;
  return <>{finding.uncertainty}</>;
}

function summaryCell(entry: VehicleEntry, currentSimMs: number, t0: number): ReactNode {
  const result = entry.vehicle.result;
  if (!result) return <span className="muted">No engine result at this position.</span>;
  return (
    <>
      <p>{result.summary_detail}</p>
      <small>
        {humanizeIdentifier(result.summary)} · {evidenceGradeWords(result.summary_evidence_grade)} ·{' '}
        {result.fresh_valid_samples} fresh valid samples · evaluated at {formatAt(currentSimMs, t0)}
      </small>
    </>
  );
}

export function MatrixTable({
  entries,
  positionMs,
  axisMaxMs,
  t0SimMs,
  rulesOpen,
  onToggleRules,
  provenance,
}: MatrixTableProps) {
  const currentSimMs = t0SimMs + positionMs;
  const n = entries.length;
  const gridStyle = { '--vehicle-count': Math.max(1, n) } as CSSProperties;

  const rowHead = (key: RowKey, title: string, note: ReactNode) => (
    <th scope="row" role="rowheader" className={`row-head row-${key}`}>
      <b>{title}</b>
      <small>{note}</small>
    </th>
  );

  const dataCell = (entry: VehicleEntry, key: RowKey, content: ReactNode, extraClass = '') => (
    <td
      key={entry.vehicle.vehicle.synthetic_code}
      role="cell"
      data-row={key}
      data-vehicle={entry.vehicle.vehicle.synthetic_code}
      data-key-evidence={entry.assessment.conclusion.key === key ? 'true' : undefined}
      className={`data-cell cell-${key}${unknownClass(entry.assessment, key)}${keyClass(
        entry.assessment,
        key,
      )}${extraClass ? ` ${extraClass}` : ''}`}
    >
      {keyMark(entry.assessment, key)}
      {content}
    </td>
  );

  const rows: Array<{
    key: RowKey;
    title: string;
    note: ReactNode;
    expanded?: boolean;
    render: (entry: VehicleEntry) => ReactNode;
  }> = [
    {
      key: 'conclusion',
      title: 'What can we conclude?',
      note: 'From delivered reports only',
      render: (entry) => (
        <div className={`conclusion conclusion-${entry.assessment.conclusion.kind}`}>
          <div className="conclusion-title">
            <StatusIcon kind={entry.assessment.conclusion.kind} />
            <span>{entry.assessment.conclusion.title}</span>
          </div>
          <p>{entry.assessment.conclusion.text}</p>
          {entry.assessment.conclusion.detail &&
            entry.assessment.conclusion.detail !== entry.assessment.conclusion.text && (
              <small>{entry.assessment.conclusion.detail}</small>
            )}
        </div>
      ),
    },
    {
      key: 'owner',
      title: 'What does the owner see?',
      note: 'Owner display, reported by the vehicle',
      render: (entry) => renderOwner(entry, t0SimMs),
    },
    {
      key: 'received',
      title: 'What did we receive?',
      note: 'Received progress, reconstructed from delivered bytes',
      render: (entry) => renderReceived(entry, t0SimMs),
    },
    {
      key: 'moving',
      title: 'Is data arriving now?',
      note: 'Throughput in the last report',
      render: (entry) => renderMoving(entry, t0SimMs),
    },
    {
      key: 'age',
      title: 'How old is the last report?',
      note: 'Time since the last delivered report',
      render: (entry) => renderAge(entry, t0SimMs),
    },
    {
      key: 'last',
      title: 'What was reported last?',
      note: 'Stage and connection',
      render: (entry) => renderLast(entry, t0SimMs),
    },
    {
      key: 'trace',
      title: 'How did it get here?',
      note: (
        <span className="legend">
          <span className="lg lg-received">Received</span>
          <span className="lg lg-owner">Owner display</span>
          <span>Hatching: state unknown.</span>
        </span>
      ),
      render: (entry) => (
        <TraceChart
          reports={entry.vehicle.reports}
          unknown={entry.assessment.unknown}
          currentSimMs={currentSimMs}
          axisMaxMs={axisMaxMs}
          t0SimMs={t0SimMs}
          vehicleLabel={entry.vehicle.vehicle.synthetic_code}
        />
      ),
    },
    {
      key: 'next',
      title: 'What to check next?',
      note: 'From the diagnostic policy',
      render: (entry) => <>{nextCheck(entry)}</>,
    },
    {
      key: 'tell',
      title: 'What to tell the owner?',
      note: 'Suggested wording from the engine',
      render: (entry) =>
        entry.assessment.conclusion.tell ? (
          <>“{entry.assessment.conclusion.tell}”</>
        ) : (
          <span className="muted">No wording suggested.</span>
        ),
    },
  ];

  if (rulesOpen) {
    rows.push(
      {
        key: 'rule',
        title: 'Which rule was met?',
        note: 'Engine threshold and classification',
        expanded: true,
        render: (entry) => ruleCell(entry, t0SimMs),
      },
      {
        key: 'evidence',
        title: 'What evidence is this based on?',
        note: 'Compared values at this position',
        expanded: true,
        render: (entry) => {
          const finding = findingForDetails(entry);
          return finding ? (
            evidenceList(finding, t0SimMs)
          ) : (
            <span className="muted">No finding evidence at this position.</span>
          );
        },
      },
      {
        key: 'history',
        title: 'What happened to the finding?',
        note: 'Engine diagnostic events so far',
        expanded: true,
        render: (entry) => {
          const finding = findingForDetails(entry);
          return finding ? (
            historyList(finding, t0SimMs)
          ) : (
            <span className="muted">No finding event yet.</span>
          );
        },
      },
      {
        key: 'uncertainty',
        title: 'What does it not tell us?',
        note: 'Limits of the finding',
        expanded: true,
        render: (entry) => uncertaintyCell(entry),
      },
      {
        key: 'summary',
        title: 'What did the engine summarise?',
        note: 'Diagnostic result at this position',
        expanded: true,
        render: (entry) => summaryCell(entry, currentSimMs, t0SimMs),
      },
    );
  }

  return (
    <div className="matrix-panel">
      <div className="matrix-scroll">
        <table
          className="matrix"
          role="table"
          style={gridStyle}
          aria-label="Comparison of vehicle observations at the current position"
        >
          <caption className="vh">
            Comparison of {n} vehicles at t = {Math.round(positionMs / 1000)} s. Each row asks one
            question of every vehicle; cells follow the vehicle, not the column position.
          </caption>
          <thead role="rowgroup">
            <tr role="row">
              <td className="corner" role="cell" aria-hidden="true" />
              {entries.map((entry) => (
                <th
                  key={entry.vehicle.vehicle.synthetic_code}
                  scope="col"
                  role="columnheader"
                  className="vehicle-head"
                  data-vehicle={entry.vehicle.vehicle.synthetic_code}
                >
                  <b>{entry.vehicle.vehicle.synthetic_code}</b>
                  <small>{entry.vehicle.vehicle.target_version} target</small>
                </th>
              ))}
            </tr>
          </thead>
          <tbody role="rowgroup">
            {rows.map((row) => (
              <tr key={row.key} role="row" className={row.expanded ? 'expanded-row' : undefined}>
                {rowHead(row.key, row.title, row.note)}
                {entries.map((entry) =>
                  dataCell(entry, row.key, row.render(entry), row.expanded ? 'long-cell' : ''),
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="table-foot">
        <button
          type="button"
          className="btn btn-small"
          aria-expanded={rulesOpen}
          aria-controls="matrix-extra-note"
          onClick={onToggleRules}
        >
          {rulesOpen ? 'Hide rules and limits' : 'Show rules and limits'}
        </button>
        <span className="sub" id="matrix-extra-note">
          {NO_CAUSE_NOTE}
        </span>
      </div>
      {provenance && (
        <p className="provenance">
          Policy {provenance.policyVersion} · {provenance.policyHash} · Engine{' '}
          {provenance.engineVersion}. Recorded output only; not live monitoring.
        </p>
      )}
    </div>
  );
}
