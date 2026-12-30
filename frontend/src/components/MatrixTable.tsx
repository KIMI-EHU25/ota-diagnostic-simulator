import type { CSSProperties, ReactNode } from 'react';
import type { FindingView, VehicleAtPosition } from '@/contracts';
import type { ReportFormat } from '@/source';
import type { SourceWords } from '@/source/words';
import type { Assessment, ConclusionKind, KeyRow } from '@/diagnosis';
import {
  NO_CAUSE_NOTE,
  checkObservedText,
  checkResultWord,
  checkTitle,
  evidenceGradeWords,
  keyRowForFinding,
  movingNote,
  nextCheckText,
  summaryLabel,
  titleForFinding,
} from '@/diagnosis';
import {
  comparedEntries,
  formatAt,
  formatEta,
  formatMB,
  formatMbps,
  formatPercent,
  formatSecondsValue,
  formatStage,
  formatT,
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
  positionMs: number | null;
  vehiclePositionMs?: Readonly<Record<string, number | null>>;
  axisMaxMs: number;
  t0SimMs: number;
  rulesOpen: boolean;
  onToggleRules: () => void;
  provenance: { policyVersion: string; policyHash: string; engineVersion: string } | null;
  words: SourceWords;
  notCurrent?: boolean;
  notCurrentNote?: string;
  /** Only for a source with estimates; null means that there is none for this moment. */
  remainingMs?: Readonly<Record<string, number | null>>;
  /** Only for a source that can save a report. */
  onSaveReport?: (code: string, format: ReportFormat) => void;
}

type RowKey =
  | 'conclusion'
  | 'checks'
  | KeyRow
  | 'trace'
  | 'next'
  | 'tell'
  | 'report'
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

function keyRowsFor(assessment: Assessment): ReadonlySet<KeyRow> {
  const rows = new Set<KeyRow>();
  for (const finding of assessment.openFindings) {
    const row = keyRowForFinding(finding);
    if (row !== null) rows.add(row);
  }
  if (rows.size === 0 && assessment.conclusion.key !== null) rows.add(assessment.conclusion.key);
  return rows;
}

function keyClass(assessment: Assessment, row: RowKey): string {
  if (!keyRowsFor(assessment).has(row as KeyRow)) return '';
  return ` key key-${tint(assessment.conclusion.kind)}`;
}

function unknownClass(assessment: Assessment, row: RowKey): string {
  return assessment.unknown && UNKNOWN_ROWS.has(row) ? ' is-unknown' : '';
}

function keyMark(assessment: Assessment, row: RowKey): ReactNode {
  return keyRowsFor(assessment).has(row as KeyRow) ? (
    <span className="ke">Key evidence</span>
  ) : null;
}

function NoReport({ words }: { words: SourceWords }) {
  return <span className="muted">{words.noReport}</span>;
}

function renderOwner(entry: VehicleEntry, t0: number, words: SourceWords): ReactNode {
  const { assessment } = entry;
  if (!assessment.hasReport) return <NoReport words={words} />;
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
        {last !== null && <ProgressBar kind="owner" value={last.value} hatched />}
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

function renderReceived(entry: VehicleEntry, t0: number, words: SourceWords): ReactNode {
  const { assessment } = entry;
  if (!assessment.hasReport) return <NoReport words={words} />;
  const reading = assessment.receivedProgress;
  const owner = assessment.ownerDisplay;
  const ownerValue = owner.state === 'current' ? owner.value : owner.last?.value;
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
        {last !== null && (
          <ProgressBar
            kind="received"
            value={last.value.progress_pct}
            marker={ownerValue}
            hatched
          />
        )}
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

function renderMoving(
  entry: VehicleEntry,
  t0: number,
  words: SourceWords,
  remaining?: number | null,
): ReactNode {
  const { assessment } = entry;
  if (!assessment.hasReport) return <NoReport words={words} />;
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
          {remaining === null && <small>{movingNote(null)}</small>}
        </div>
      </>
    );
  }
  if (assessment.terminal) {
    return <span className="val">Update ended</span>;
  }
  const latest = entry.vehicle.latest_report;
  const note =
    typeof remaining === 'number'
      ? `Estimate: ${formatEta(remaining).toLowerCase()}, virtual time`
      : movingNote(latest?.reported_stage ?? null);
  return (
    <>
      <div className="two">
        <span className="val">{formatMbps(reading.value)} Mbps</span>
        <small>{note}</small>
      </div>
    </>
  );
}

function renderAge(entry: VehicleEntry, t0: number, words: SourceWords): ReactNode {
  const { assessment } = entry;
  const report = entry.vehicle.latest_report;
  if (!assessment.hasReport || !report) return <NoReport words={words} />;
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
        <span className="val">
          {assessment.ageMs === null ? 'Age not reported' : formatSecondsValue(assessment.ageMs)}
        </span>
        <small>Received at {formatAt(report.source_sim_ms, t0)}</small>
      </div>
    </>
  );
}

function renderLast(entry: VehicleEntry, t0: number, words: SourceWords): ReactNode {
  const { assessment } = entry;
  if (!assessment.hasReport) return <NoReport words={words} />;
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
  const findings = entry.assessment.findings;
  if (findings.length === 0) {
    return <span className="muted">No rule was met at this position.</span>;
  }
  return (
    <>
      {findings.map((finding) => (
        <div className="detail-finding" key={finding.occurrence_id} data-finding={finding.code}>
          <p>{finding.threshold}</p>
          <small>
            {finding.code} · {humanizeIdentifier(finding.classification)} ·{' '}
            {evidenceGradeWords(finding.evidence_grade)} · detected at{' '}
            {formatAt(finding.detected_sim_ms, t0)}
          </small>
        </div>
      ))}
    </>
  );
}

function uncertaintyCell(entry: VehicleEntry): ReactNode {
  const findings = entry.assessment.findings;
  if (findings.length === 0) {
    return <span className="muted">No finding is open at this position.</span>;
  }
  return (
    <>
      {findings.map((finding) => (
        <div className="detail-finding" key={finding.occurrence_id} data-finding={finding.code}>
          {finding.uncertainty}
        </div>
      ))}
    </>
  );
}

function summaryCell(entry: VehicleEntry, t0: number): ReactNode {
  const result = entry.vehicle.result;
  if (!result) return <span className="muted">No engine result at this position.</span>;
  return (
    <>
      <p>{result.summary_detail}</p>
      <small>
        {summaryLabel(result.summary)} · {evidenceGradeWords(result.summary_evidence_grade)} ·{' '}
        {result.fresh_valid_samples !== null && (
          <>{result.fresh_valid_samples} fresh valid samples · </>
        )}
        evaluated at {formatAt(result.sim_ms, t0)}
      </small>
    </>
  );
}

function conclusionCell(entry: VehicleEntry, t0: number): ReactNode {
  const { assessment } = entry;
  const { conclusion } = assessment;
  return (
    <div className={`conclusion conclusion-${conclusion.kind}`}>
      <div className="conclusion-title">
        <StatusIcon kind={conclusion.kind} />
        <span>{conclusion.title}</span>
      </div>
      <p>{conclusion.text}</p>
      {conclusion.detail && conclusion.detail !== conclusion.text && (
        <small>{conclusion.detail}</small>
      )}
      {assessment.suspendedFindings.map((finding) => (
        <p
          className="earlier-finding"
          key={finding.occurrence_id}
          data-suspended={finding.occurrence_id}
        >
          {`${titleForFinding(finding)}, confirmed at ${formatAt(
            finding.detected_sim_ms,
            t0,
          )}. Not confirmed at present.`}
        </p>
      ))}
    </div>
  );
}

function notKnownReason(entry: VehicleEntry): string {
  const active = [...entry.assessment.openFindings, ...entry.assessment.suspendedFindings];
  if (active.length > 0) {
    return [...new Set(active.map((finding) => finding.uncertainty))].join(' ');
  }
  if (entry.assessment.assessment === 'UNKNOWN') {
    return entry.assessment.conclusion.text;
  }
  return '';
}

function checksCell(entry: VehicleEntry): ReactNode {
  const { checks } = entry.assessment;
  const result = entry.vehicle.result;
  if (checks.length === 0) {
    return <span className="muted">No check result at this position.</span>;
  }
  return (
    <ul className="checks" aria-label="Engine checks">
      {checks.map((check) => {
        const observed = result ? checkObservedText(check, result.sim_ms) : null;
        return (
          <li
            key={check.code}
            className={`check check-${check.result.toLowerCase()}`}
            data-check={check.code}
            data-check-result={check.result}
          >
            <span className="check-name">{checkTitle(check)}</span>{' '}
            <span className="check-result">{checkResultWord(check.result)}</span>
            <span className="check-reason">
              {' — '}
              {check.reason}
              {observed ? ` ${observed}.` : ''}
            </span>
          </li>
        );
      })}
    </ul>
  );
}

export function MatrixTable({
  entries,
  positionMs,
  vehiclePositionMs,
  axisMaxMs,
  t0SimMs,
  rulesOpen,
  onToggleRules,
  provenance,
  words,
  notCurrent = false,
  notCurrentNote = words.linkReconnecting,
  remainingMs,
  onSaveReport,
}: MatrixTableProps) {
  const simAt = (entry: VehicleEntry): number | null => {
    const at = vehiclePositionMs?.[entry.vehicle.vehicle.synthetic_code];
    return at === null || at === undefined ? null : t0SimMs + at;
  };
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
      data-assessment={
        key === 'conclusion' && entry.assessment.assessment !== null
          ? entry.assessment.assessment
          : undefined
      }
      data-key-evidence={keyRowsFor(entry.assessment).has(key as KeyRow) ? 'true' : undefined}
      className={`data-cell cell-${key}${unknownClass(entry.assessment, key)}${keyClass(
        entry.assessment,
        key,
      )}${extraClass ? ` ${extraClass}` : ''}`}
    >
      {keyMark(entry.assessment, key)}
      {vehiclePositionMs?.[entry.vehicle.vehicle.synthetic_code] === null ? (
        <span className="muted">{words.downloadNotStarted}</span>
      ) : (
        content
      )}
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
      key: 'owner',
      title: 'What does the owner see?',
      note: 'Owner display, reported by the vehicle',
      render: (entry) => renderOwner(entry, t0SimMs, words),
    },
    {
      key: 'received',
      title: 'What did we receive?',
      note: 'Received progress, reconstructed from delivered bytes',
      render: (entry) => renderReceived(entry, t0SimMs, words),
    },
    {
      key: 'moving',
      title: 'Is data arriving now?',
      note: 'Throughput in the last report',
      render: (entry) =>
        renderMoving(entry, t0SimMs, words, remainingMs?.[entry.vehicle.vehicle.synthetic_code]),
    },
    {
      key: 'age',
      title: 'How old is the last report?',
      note: 'Time since the last delivered report',
      render: (entry) => renderAge(entry, t0SimMs, words),
    },
    {
      key: 'last',
      title: 'What was reported last?',
      note: 'Stage and connection',
      render: (entry) => renderLast(entry, t0SimMs, words),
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
      render: (entry) => {
        const currentSimMs = simAt(entry);
        return currentSimMs === null ? (
          <span className="muted">{words.noReport}</span>
        ) : (
          <TraceChart
            reports={entry.vehicle.reports}
            unknown={entry.assessment.unknown}
            currentSimMs={currentSimMs}
            axisMaxMs={axisMaxMs}
            t0SimMs={t0SimMs}
            vehicleLabel={entry.vehicle.vehicle.synthetic_code}
          />
        );
      },
    },
    {
      key: 'conclusion',
      title: 'What can we conclude?',
      note: 'From the engine assessment and delivered reports',
      render: (entry) => conclusionCell(entry, t0SimMs),
    },
    {
      key: 'checks',
      title: 'What is not known?',
      note: 'The uncertainty or reason, then every engine check and its result',
      render: (entry) => (
        <>
          {notKnownReason(entry) ? <p>{notKnownReason(entry)}</p> : null}
          <h3 className="checks-heading">Which checks were made?</h3>
          {checksCell(entry)}
        </>
      ),
    },
    {
      key: 'next',
      title: 'What to check next?',
      note: 'From the diagnostic policy',
      render: (entry) => <>{nextCheckText(entry.assessment)}</>,
    },
    {
      key: 'tell',
      title: 'What to tell the owner?',
      note: 'Suggested wording',
      render: (entry) =>
        entry.assessment.conclusion.tell ? (
          <>“{entry.assessment.conclusion.tell}”</>
        ) : (
          <span className="muted">No wording suggested.</span>
        ),
    },
  ];

  if (onSaveReport !== undefined) {
    rows.push({
      key: 'report',
      title: 'Save the report',
      note: 'Everything up to the moment of saving',
      render: (entry) => {
        const code = entry.vehicle.vehicle.synthetic_code;
        return (
          <div className="report-buttons">
            {(['html', 'json'] as const).map((format) => (
              <button
                key={format}
                type="button"
                className="btn btn-small"
                onClick={() => onSaveReport(code, format)}
              >
                {format.toUpperCase()}
                <span className="vh"> report of {code}</span>
              </button>
            ))}
          </div>
        );
      },
    });
  }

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
        note: 'Compared values in this result',
        expanded: true,
        render: (entry) =>
          entry.assessment.findings.length > 0 ? (
            <>
              {entry.assessment.findings.map((finding) => (
                <div
                  className="detail-finding"
                  key={finding.occurrence_id}
                  data-finding={finding.code}
                >
                  {evidenceList(finding, t0SimMs)}
                </div>
              ))}
            </>
          ) : (
            <span className="muted">No finding evidence at this position.</span>
          ),
      },
      {
        key: 'history',
        title: 'What happened to the finding?',
        note: 'Engine diagnostic events so far',
        expanded: true,
        render: (entry) =>
          entry.assessment.findings.length > 0 ? (
            <>
              {entry.assessment.findings.map((finding) => (
                <div
                  className="detail-finding"
                  key={finding.occurrence_id}
                  data-finding={finding.code}
                >
                  {historyList(finding, t0SimMs)}
                </div>
              ))}
            </>
          ) : (
            <span className="muted">No finding event yet.</span>
          ),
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
        note: 'Diagnostic result shown',
        expanded: true,
        render: (entry) => summaryCell(entry, t0SimMs),
      },
    );
  }

  return (
    <div
      className={`matrix-panel${notCurrent ? ' is-not-current' : ''}`}
      data-not-current={notCurrent ? 'true' : undefined}
    >
      {notCurrent && <p className="not-current-note">{notCurrentNote}</p>}
      <div className="matrix-scroll">
        <table
          className="matrix"
          role="table"
          style={gridStyle}
          aria-label="Comparison of vehicle observations at the current position"
        >
          <caption className="vh">
            Comparison of {n} vehicles at engine result{' '}
            {positionMs === null
              ? 'different vehicle times'
              : entries[0]?.vehicle.result
                ? formatAt(entries[0].vehicle.result.sim_ms, t0SimMs)
                : `t = ${Math.round(positionMs / 1000)} s`}
            . Each row asks one question of every vehicle; cells follow the vehicle, not the column
            position.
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
                  {positionMs === null && (
                    <small className="vehicle-time">
                      {(() => {
                        const at = vehiclePositionMs?.[entry.vehicle.vehicle.synthetic_code];
                        return at === null || at === undefined
                          ? words.downloadNotStarted
                          : `t = ${formatT(at, 0)}`;
                      })()}
                    </small>
                  )}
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
          {provenance.engineVersion}. {words.tableNote}
        </p>
      )}
    </div>
  );
}
