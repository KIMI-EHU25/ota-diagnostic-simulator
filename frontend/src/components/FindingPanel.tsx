/**
 * One finding with everything that the server says about it.  The reports it stands on are the
 * delivered ones, read by their numbers; what is not delivered is not worked out here.
 */

import type { DeliveredReport, EvidenceState, FindingView } from '@/contracts';
import { evidenceGradeWords, severityWords, titleForFinding } from '@/diagnosis';
import {
  formatAt,
  formatMbps,
  formatMB,
  formatPercent,
  formatSecondsValue,
  formatStage,
  humanizeIdentifier,
} from '@/format';
import { PHASE_WORDS, evidenceList } from './Conclusion';

/** What the finding is now, with the time of its last change. */
function statusWords(finding: FindingView, t0: number): string {
  const last = finding.evidence_history.at(-1);
  const at = formatAt(finding.resolved_sim_ms ?? last?.sim_ms ?? finding.detected_sim_ms, t0);
  switch (finding.status) {
    case 'OPEN':
      return last?.phase === 'FINDING_RESUMED' ? `Open again since ${at}` : `Open since ${at}`;
    case 'SUSPENDED':
      return `Suspended since ${at}: not confirmed at present`;
    case 'RESOLVED':
      return `Resolved at ${at}`;
    case 'ENDED_UNRESOLVED':
      return `Ended at ${at} without recovery`;
  }
}

const FRESH: Record<EvidenceState, string> = {
  CURRENT: 'Current reports arrive.',
  STALE: 'No current reports: everything here is from the past.',
  NONE: 'No report has arrived yet.',
  FINAL: 'The vehicle has sent its final report.',
  ENDED: 'The simulation has ended without a final report: everything here is from the past.',
};

export function FindingPanel({
  finding,
  open,
  onToggle,
  evidence,
  evidenceState,
  ageMs,
  t0SimMs: t0,
}: {
  finding: FindingView;
  open: boolean;
  onToggle: () => void;
  evidence: ReadonlyMap<number, DeliveredReport>;
  evidenceState: EvidenceState;
  ageMs: number | null;
  t0SimMs: number;
}) {
  const id = `finding-${finding.occurrence_id}`;
  return (
    <article className="finding" data-finding={finding.code} data-status={finding.status}>
      <h3>
        <button
          type="button"
          className="finding-toggle"
          aria-expanded={open}
          aria-controls={id}
          onClick={onToggle}
        >
          <span aria-hidden="true">{open ? '▾' : '▸'}</span> {titleForFinding(finding)}
        </button>
      </h3>
      <p>
        {statusWords(finding, t0)}. {severityWords(finding.severity)} severity.
      </p>
      {open && (
        <div id={id} className="finding-body">
          <dl className="evidence-list">
            <Line name="threshold" title="Rule that was met">
              {finding.threshold}
            </Line>
            <Line name="began" title="The condition began">
              {formatAt(finding.first_seen_sim_ms, t0)}
            </Line>
            <Line name="confirmed" title="Confirmed as a finding">
              {formatAt(finding.detected_sim_ms, t0)}
            </Line>
            <Line name="last-seen" title="Last supported by the reports">
              {formatAt(finding.last_seen_sim_ms, t0)}
            </Line>
            <Line name="fresh" title="How fresh the data are">
              {FRESH[evidenceState]}
              {ageMs !== null &&
                evidenceState !== 'FINAL' &&
                ` The last report is ${formatSecondsValue(ageMs)} old.`}
            </Line>
            <Line name="grade" title="Strength of the evidence">
              {evidenceGradeWords(finding.evidence_grade)}
            </Line>
          </dl>
          <h4>Observed values</h4>
          {evidenceList(finding, t0)}
          <h4>Reports it stands on</h4>
          <Reports numbers={finding.sample_refs} evidence={evidence} t0={t0} />
          <h4>What happened to it</h4>
          <ol className="finding-history">
            {finding.evidence_history.map((entry, index) => (
              <li key={`${entry.phase} ${entry.sim_ms} ${index}`} data-phase={entry.phase}>
                <p>
                  <b>{PHASE_WORDS[entry.phase]}</b> at {formatAt(entry.sim_ms, t0)}
                  {entry.reason !== null && `: ${humanizeIdentifier(entry.reason)}`}
                </p>
                {evidenceList(entry, t0)}
                <details>
                  <summary>Reports of that moment ({entry.sample_refs.length})</summary>
                  <Reports numbers={entry.sample_refs} evidence={evidence} t0={t0} />
                </details>
              </li>
            ))}
          </ol>
          <h4>What it does not tell</h4>
          <p data-uncertainty>{finding.uncertainty}</p>
          <h4>Next check</h4>
          <p data-finding-next>{finding.suggested_next_check}</p>
        </div>
      )}
    </article>
  );
}

function Line({
  name,
  title,
  children,
}: {
  name: string;
  title: string;
  children: React.ReactNode;
}) {
  return (
    <div data-line={name}>
      <dt>{title}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function Reports({
  numbers,
  evidence,
  t0,
}: {
  numbers: readonly number[];
  evidence: ReadonlyMap<number, DeliveredReport>;
  t0: number;
}) {
  if (numbers.length === 0) return <p className="muted">The server names no report for it.</p>;
  return (
    <ul className="finding-reports">
      {numbers.map((number) => {
        const report = evidence.get(number);
        return (
          <li key={number} data-report={number} data-there={report !== undefined}>
            {report === undefined ? (
              `Report ${number}: its content is not here yet`
            ) : (
              <>
                <b>{formatAt(report.source_sim_ms, t0)}</b> {formatStage(report.reported_stage)},{' '}
                {formatMB(report.retained_bytes)} MB received,{' '}
                {formatPercent(report.displayed_progress_pct)} displayed,{' '}
                {formatMbps(report.throughput_mbps)} Mbps, {report.retries} retries
                {!report.connected && ', not connected'}
              </>
            )}
          </li>
        );
      })}
    </ul>
  );
}
