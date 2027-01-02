import { request, shaped } from '@/frame';

/** What the evaluation may ask for: it only reads, and only about one ended session. */

export interface Session {
  id: string;
  synthetic_code: string;
  runner_state: string;
  starting_version: string;
  target_version: string;
}
export interface Truth {
  session_id: string;
  scenario_title: string;
  seed: number;
  config: {
    faults: {
      transfer_freeze: { at_download_ms: number; timeout_ms: number } | null;
      display_freeze: {
        at_download_ms: number;
        until_download_ms: number;
        frozen_pct: string;
      } | null;
      telemetry_suppression: {
        after_download_ms: number;
        resume_at_download_ms: number | null;
      } | null;
      [other: string]: unknown;
    };
  };
  internal_outcome: string;
  failure_reason: string | null;
  installed_version: string;
  transitions: readonly { sim_ms: number; to_stage: string; reason: string }[];
}
export interface Finding {
  occurrence_id: string;
  code: string;
  uncertainty: string;
  evidence_history: readonly { phase: string; sim_ms: number }[];
}
export interface Report {
  content: {
    session: { id: string; observed_outcome: string; runner_state: string };
    cutoff_sim_ms: number;
    evidence: { last_report_source_sim_ms: number | null };
    readings: {
      reported_version: {
        value: string | null;
        last: { value: string; at_sim_ms: number } | null;
      };
    };
    findings: readonly Finding[];
    timeline: readonly { sim_ms: number; kind: string; text: string }[];
    limitations: readonly string[];
  };
}

const isTruth = (raw: unknown): Truth | null => {
  const truth = shaped<Truth>(raw, {
    session_id: 'string',
    scenario_title: 'string',
    seed: 'number',
    config: 'object',
    internal_outcome: 'string',
    failure_reason: 'text or null',
    installed_version: 'string',
    transitions: 'array',
  });
  return truth !== null && shaped(truth.config, { faults: 'object' }) !== null ? truth : null;
};
const isReport = (raw: unknown): Report | null => {
  const report = shaped<Report>(raw, { content: 'object' });
  const content =
    report &&
    shaped(report.content, {
      session: 'object',
      cutoff_sim_ms: 'number',
      evidence: 'object',
      readings: 'object',
      findings: 'array',
      timeline: 'array',
      limitations: 'array',
    });
  return content === null ? null : report;
};

const one = (id: string) => `/sessions/${encodeURIComponent(id)}`;

export const readSession = (id: string, signal: AbortSignal) =>
  request(
    one(id),
    (raw) =>
      shaped<Session>(raw, { id: 'string', synthetic_code: 'string', runner_state: 'string' }),
    signal,
  );
/** The token goes into this one header and is kept nowhere. */
export const readTruth = (id: string, token: string, signal: AbortSignal) =>
  request(`${one(id)}/ground-truth`, isTruth, signal, { headers: { 'X-Evaluator-Token': token } });
export const readReport = (id: string, signal: AbortSignal) =>
  request(`${one(id)}/report?format=json`, isReport, signal);
