import {
  formatAt,
  formatPercent,
  formatSecondsValue,
  formatStage,
  humanizeIdentifier,
} from '@/format';
import type { Finding, Report, Truth } from './api';

/** The truth beside what the engine said, in words and with times from the start of the download. */
export interface Comparison {
  rows: readonly { question: string; truth: readonly string[]; engine: readonly string[] }[];
  stages: readonly { stage: string; truth: string; reported: string | null }[];
  unknowable: readonly string[];
}

const OUTCOMES: Readonly<Record<string, string>> = {
  COMPLETED: 'Completed',
  FAILED: 'Failed',
  CANCELLED: 'Cancelled',
  UNCONFIRMED: 'Unconfirmed',
  PENDING: 'Not ended',
};
const PHASES: Readonly<Record<string, string>> = {
  FINDING_OPENED: 'opened',
  FINDING_SUSPENDED: 'suspended',
  FINDING_RESUMED: 'taken up again',
  FINDING_RECOVERED: 'recovered',
  FINDING_ENDED_UNRESOLVED: 'ended without recovery',
};
const outcome = (name: string): string => OUTCOMES[name] ?? humanizeIdentifier(name);

interface Fault {
  from: number;
  to: number | null;
  text: string;
  /** What no report can show, whatever the engine does with it. */
  hidden: string;
  finding: string;
}

export function compare(truth: Truth, { content }: Report): Comparison {
  const { faults } = truth.config;
  const start = truth.transitions.find((one) => one.to_stage === 'DOWNLOADING')?.sim_ms ?? null;
  const t0 = start ?? 0;
  const at = (simMs: number) => formatAt(simMs, t0);
  const last = content.evidence.last_report_source_sim_ms;
  const end = content.cutoff_sim_ms;
  const final = truth.transitions.at(-1);

  const planned: Fault[] = [];
  const {
    transfer_freeze: freeze,
    display_freeze: display,
    telemetry_suppression: silence,
  } = faults;
  if (freeze !== null)
    planned.push({
      from: t0 + freeze.at_download_ms,
      to: t0 + freeze.at_download_ms + freeze.timeout_ms,
      text: `The transfer stops. After ${formatSecondsValue(freeze.timeout_ms)} the vehicle gives up`,
      hidden:
        'That the transfer itself stopped: the reports show only that no byte arrived. A vehicle that is busy with work it does not report looks the same.',
      finding: 'DOWNLOAD_STALLED',
    });
  if (display !== null)
    planned.push({
      from: t0 + display.at_download_ms,
      to: t0 + display.until_download_ms,
      text: `The owner display stays at ${formatPercent(display.frozen_pct)}`,
      hidden:
        'That the display was held back: the reports show only that it and the received bytes disagree, not which part of the vehicle causes it.',
      finding: 'PROGRESS_REPORTING_MISMATCH',
    });
  if (silence !== null)
    planned.push({
      from: t0 + silence.after_download_ms,
      to: silence.resume_at_download_ms === null ? null : t0 + silence.resume_at_download_ms,
      text: 'No report is delivered',
      hidden:
        'Why no report came, and that the update went on meanwhile: a vehicle without power or connection is silent in the same way.',
      finding: 'TELEMETRY_STALE',
    });
  // A session that was cancelled before never came to it.
  const reached = planned.filter((one) => start !== null && one.from <= end);
  const others = Object.entries(faults).filter(
    ([name, value]) =>
      !['transfer_freeze', 'display_freeze', 'telemetry_suppression'].includes(name) &&
      value !== null &&
      value !== false &&
      !(Array.isArray(value) && value.length === 0),
  );

  const said = (finding: Finding): string => {
    const opened = finding.evidence_history.find((one) => one.phase === 'FINDING_OPENED');
    const cause = reached.find((one) => one.finding === finding.code);
    const after =
      opened !== undefined && cause !== undefined && opened.sim_ms >= cause.from
        ? `, ${formatSecondsValue(opened.sim_ms - cause.from)} after the fault began`
        : '';
    const phases = finding.evidence_history.map(
      ({ phase, sim_ms }) => `${PHASES[phase] ?? humanizeIdentifier(phase)} at ${at(sim_ms)}`,
    );
    return `${humanizeIdentifier(finding.code)}: ${phases.join(', ')}${after}`;
  };

  const ended =
    final !== undefined && ['COMPLETED', 'FAILED', 'CANCELLED'].includes(final.to_stage);
  const reportedEnd = content.session.observed_outcome;
  const silentEnd = reportedEnd === 'UNCONFIRMED' || reportedEnd === 'PENDING';
  const version = content.readings.reported_version;

  const firstReport = new Map<string, number>();
  for (const { kind, text, sim_ms } of content.timeline) {
    const stage =
      kind === 'REPORTED_STAGE' ? /^The vehicle reports ([A-Z_]+)$/.exec(text)?.[1] : null;
    if (stage && !firstReport.has(stage)) firstReport.set(stage, sim_ms);
  }
  const stages = truth.transitions.map(({ to_stage, sim_ms }) => {
    const reported = firstReport.get(to_stage);
    return {
      stage: formatStage(to_stage),
      truth: at(sim_ms),
      reported: reported === undefined ? null : at(reported),
    };
  });

  const unseen = stages.filter((one) => one.reported === null).map((one) => one.stage);
  const unknowable = [
    ...(ended && silentEnd
      ? [
          `How the update ended. It ${final.to_stage === 'COMPLETED' ? 'was completed' : 'ended'} at ${at(final.sim_ms)}, but ${
            last === null ? 'no report ever came' : `the last report is from ${at(last)}`
          }. Without a final report the engine names no outcome.`,
        ]
      : []),
    ...(unseen.length > 0 ? [`Stages that no report named: ${unseen.join(', ')}.`] : []),
    ...reached.map((one) => one.hidden),
  ];

  return {
    rows: [
      {
        question: 'How did it end?',
        truth: [
          ended
            ? `${outcome(truth.internal_outcome)} at ${at(final.sim_ms)}${
                truth.failure_reason === null
                  ? ''
                  : `, reason: ${humanizeIdentifier(truth.failure_reason)}`
              }`
            : `The simulation was ended at ${at(end)}, before the update came to an end`,
        ],
        engine: [
          silentEnd
            ? `${outcome(reportedEnd)}: no final report`
            : `${outcome(reportedEnd)}, from the final report`,
        ],
      },
      {
        question: 'What was injected, and what was found?',
        truth:
          planned.length + others.length === 0
            ? ['No fault']
            : [
                ...planned.map(
                  (one) =>
                    `${one.text}: ${at(one.from)}${one.to === null ? ' and for the rest' : ` to ${at(one.to)}`}${
                      reached.includes(one) ? '' : '. It was not reached'
                    }`,
                ),
                ...others.map(([name]) => `${humanizeIdentifier(name)} (not described here)`),
              ],
        engine: content.findings.length === 0 ? ['No finding'] : content.findings.map(said),
      },
      {
        question: 'Which version is installed?',
        truth: [truth.installed_version],
        engine: [
          version.value ??
            (version.last === null
              ? 'Never reported'
              : `Not known; ${version.last.value} at ${at(version.last.at_sim_ms)} was the last report`),
        ],
      },
    ],
    stages,
    unknowable,
  };
}
