/**
 * What the engine says about one vehicle, for the comparison and for the page of one vehicle.
 * Both pages use these parts, so they cannot say different things about the same state.
 */

import type { ReactNode } from 'react';
import type { ComparedValues, FindingView, VehicleAtPosition } from '@/contracts';
import type { Assessment } from '@/diagnosis';
import { checkObservedText, checkResultWord, checkTitle, titleForFinding } from '@/diagnosis';
import { comparedEntries, formatAt, humanizeIdentifier } from '@/format';
import { StatusIcon } from './StatusIcon';

export interface VehicleEntry {
  vehicle: VehicleAtPosition;
  assessment: Assessment;
}

export const PHASE_WORDS: Record<string, string> = {
  FINDING_OPENED: 'Opened',
  FINDING_SUSPENDED: 'Suspended',
  FINDING_RESUMED: 'Resumed',
  FINDING_RECOVERED: 'Recovered',
  FINDING_ENDED_UNRESOLVED: 'Ended unresolved',
};

export function evidenceList(finding: { compared_values: ComparedValues }, t0: number): ReactNode {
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

export function historyList(finding: FindingView, t0: number): ReactNode {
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

export function conclusionCell(entry: VehicleEntry, t0: number): ReactNode {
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

export function notKnownReason(entry: VehicleEntry): string {
  const active = [...entry.assessment.openFindings, ...entry.assessment.suspendedFindings];
  if (active.length > 0) {
    return [...new Set(active.map((finding) => finding.uncertainty))].join(' ');
  }
  if (entry.assessment.assessment === 'UNKNOWN') {
    return entry.assessment.conclusion.text;
  }
  return '';
}

export function checksCell(entry: VehicleEntry): ReactNode {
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
