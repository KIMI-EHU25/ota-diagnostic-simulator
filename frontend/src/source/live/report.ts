/** What the server says when it refuses, and the report of one session as a file. */

import type { CommandOutcome, ReportFormat } from '@/source/types';
import { ANSWER_MS, NoAnswer, StrangeAnswer } from './ask';

export const REPORT_TYPES = { html: 'text/html', json: 'application/json' } as const;
export const NO_ANSWER = `No answer after ${ANSWER_MS / 1000} s.`;
export const NOT_REACHED = 'The server could not be reached.';
const STRANGE = 'The answer did not come from the simulator. Is there a sign-in page in between?';

export function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** Why nobody knows what became of a request. */
export function whyNot(error: unknown): string {
  if (error instanceof NoAnswer) return NO_ANSWER;
  return error instanceof StrangeAnswer ? STRANGE : NOT_REACHED;
}

export async function serverWords(response: Response): Promise<string> {
  try {
    const body: unknown = await response.json();
    if (isObject(body) && typeof body.message === 'string' && body.message.length > 0)
      return body.message;
    if (isObject(body) && typeof body.code === 'string')
      return `The server refused the request (${body.code}).`;
  } catch {
    /* no JSON body */
  }
  return `The server answered ${response.status}.`;
}

/** A virtual time that a report names; both its forms use the same words for it. */
function timeIn(report: string, field: string): number | null {
  const found = report.match(new RegExp(`${field}[ _]sim_ms(?:":|</td><td>)(\\d+)`));
  return found === null ? null : Number(found[1]);
}

/** The vehicle and the moment that the report itself names; no moment is guessed. */
function reportName(code: string, report: string, format: ReportFormat): string {
  const at = timeIn(report, 'cutoff');
  const began = timeIn(report, 'download[ _]started');
  const moment = at === null || began === null ? '' : `-t${Math.floor((at - began) / 1000)}s`;
  return `ota-report-${code}${moment}.${format}`;
}

/** Asks for something below the session and reads the answer; the caller knows how to ask. */
export type AskReport = <T>(
  path: string,
  init: RequestInit,
  read: (response: Response) => Promise<T>,
) => Promise<T>;

/**
 * The report of one session, handed to the person as a file.  It can be made at any time: it
 * names its own moment, and while the run goes on it says that the simulation is not over.
 */
export async function saveReportFile(
  ask: AskReport,
  save: (name: string, content: Blob) => void,
  session: { id: string; code: string },
  format: ReportFormat,
): Promise<{ outcome: CommandOutcome; reason: string }> {
  try {
    const reply = await ask(
      `/sessions/${session.id}/report?format=${format}`,
      { headers: { Accept: REPORT_TYPES[format] } },
      async (response) => ({
        status: response.status,
        text: response.ok ? await response.text() : await serverWords(response),
      }),
    );
    if (reply.status >= 400)
      return {
        outcome: [502, 503, 504].includes(reply.status) ? 'not-confirmed' : 'refused',
        reason: reply.text,
      };
    // A sign-in page that repeats the address names the session too, but no cutoff.
    if (!reply.text.includes(session.id) || timeIn(reply.text, 'cutoff') === null)
      return { outcome: 'refused', reason: 'The answer is not the report of this vehicle.' };
    const name = reportName(session.code, reply.text, format);
    save(name, new Blob([reply.text], { type: REPORT_TYPES[format] }));
    return { outcome: 'done', reason: `saved as ${name}` };
  } catch (error) {
    return { outcome: 'not-confirmed', reason: whyNot(error) };
  }
}
