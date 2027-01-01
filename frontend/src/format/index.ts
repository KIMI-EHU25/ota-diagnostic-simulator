/**
 * Units, numbers and virtual time. This is a leaf helper: it does not know a
 * vehicle, a finding, a source, or how the page is laid out.
 */

type JsonScalar = string | number | boolean | null;
type ComparedValues = Record<string, JsonScalar>;

const WHOLE = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 });
const DECIMAL2 = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 });

/** Decimal strings arrive from the engine exactly as serialized (for example "50.000"). */
export function numeric(value: string | number | JsonScalar | undefined): number | null {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value !== 'string') return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** Trim trailing zeros without ever showing an unknown as zero. */
export function trimDecimal(value: number, maximumFractionDigits = 3): string {
  if (!Number.isFinite(value)) return '';
  const fixed = value.toFixed(maximumFractionDigits);
  return fixed.includes('.') ? fixed.replace(/\.?0+$/, '') : fixed;
}

export function formatPercent(value: number | string): string {
  const parsed = numeric(value);
  if (parsed === null) return '';
  return `${trimDecimal(parsed, 3)} %`;
}

export function formatPercentTight(value: number | string): string {
  const parsed = numeric(value);
  if (parsed === null) return '';
  return `${trimDecimal(parsed, 3)}%`;
}

/** Decimal MB, never GiB and never a rounded-away zero. */
export function formatMB(bytes: number): string {
  const mb = bytes / 1_000_000;
  if (mb >= 100 || Number.isInteger(mb)) return WHOLE.format(mb);
  return DECIMAL2.format(mb);
}

export function formatMbps(value: number | string): string {
  const parsed = numeric(value);
  return parsed === null ? '' : trimDecimal(parsed, 3);
}

export function formatSecondsValue(milliseconds: number): string {
  return `${Math.round(milliseconds / 1000)} s`;
}

export function formatElapsedValue(milliseconds: number): string {
  const seconds = Math.max(0, Math.round(milliseconds / 1000));
  return `${seconds} s`;
}

export function formatEta(milliseconds: number): string {
  return `About ${Math.max(1, Math.ceil(milliseconds / 1000))} s of download left`;
}

/** The clock on the wall, in the zone of the person: never used for an order or a duration. */
export function formatClock(epochMs: number): string {
  return new Date(epochMs).toLocaleTimeString('en-GB', { hour12: false });
}

/** Simulation milliseconds are absolute; t counts from t0. */
export function tOf(simMs: number, t0SimMs: number): number {
  return (simMs - t0SimMs) / 1000;
}

export function formatT(simMs: number, t0SimMs: number): string {
  return `${trimDecimal(tOf(simMs, t0SimMs), 1)} s`;
}

export function formatAt(simMs: number, t0SimMs: number): string {
  return `t = ${formatT(simMs, t0SimMs)}`;
}

export function countWord(value: number): string {
  const words = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight'];
  return words[value] ?? WHOLE.format(value);
}

const STAGES: Record<string, string> = {
  IDLE: 'Idle',
  UPDATE_AVAILABLE: 'Update available',
  PRECHECK: 'Precheck',
  CONNECTING: 'Connecting',
  DOWNLOADING: 'Downloading',
  TRANSFER_PAUSED: 'Transfer paused',
  RETRY_WAIT: 'Retry wait',
  VERIFYING: 'Verifying',
  READY_TO_INSTALL: 'Ready to install',
  INSTALLING: 'Installing',
  POST_INSTALL_CHECK: 'Post-install check',
  COMPLETED: 'Completed',
  FAILED: 'Failed',
  CANCELLED: 'Cancelled',
};

export function formatStage(stage: string): string {
  return (
    STAGES[stage] ??
    stage
      .toLowerCase()
      .replace(/_/g, ' ')
      .replace(/^./, (first) => first.toUpperCase())
  );
}

export function humanizeIdentifier(identifier: string): string {
  return identifier
    .toLowerCase()
    .replace(/_/g, ' ')
    .replace(/^./, (first) => first.toUpperCase());
}

const VALUE_LABELS: Record<string, string> = {
  retained_bytes: 'Retained bytes',
  retained_progress_pct: 'Received share',
  displayed_progress_pct: 'Owner display',
  gap_pp: 'Gap',
  throughput_mbps: 'Throughput',
  unchanged_elapsed_ms: 'Unchanged for',
  age_ms: 'Report age',
  stale_after_ms: 'Stale after',
  expected_heartbeat_ms: 'Expected heartbeat',
  last_report_sim_ms: 'Last report',
  last_reported_stage: 'Last reported stage',
  connected: 'Connected',
  continuing_progress: 'Progress continuing',
  stage: 'Stage',
  sim_ms: 'Evaluation time',
  sample_count: 'Samples',
  reports_in_window: 'Reports in window',
  first_report_sim_ms: 'First report',
  window_ms: 'Window',
  retries: 'Retries',
  mean_mbps: 'Mean rate',
  retries_in_window: 'Retries in the window',
  threshold_gt: 'Allowed at most',
  window_end_report_sim_ms: 'Window ends with the report at',
  fresh_reports: 'Fresh reports in a row',
  spacing_ms: 'Time between them',
  terminal_stage: 'Final stage',
  failure_code: 'Failure code',
};

export function comparedValueLabel(key: string): string {
  return VALUE_LABELS[key] ?? humanizeIdentifier(key);
}

/** A readable value for the evidence expansion, using the same units as the page. */
export function formatComparedValue(key: string, value: JsonScalar, t0SimMs: number): string {
  if (value === null) return 'Not available';
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'number') return formatComparedNumber(key, value, t0SimMs);
  const parsed = numeric(value);
  if (parsed !== null && /^[+-]?\d+(\.\d+)?$/.test(value)) {
    return formatComparedNumber(key, parsed, t0SimMs);
  }
  if (key === 'last_reported_stage' || key === 'stage' || key === 'terminal_stage')
    return formatStage(value);
  if (key === 'last_report_sim_ms' || key === 'sim_ms') return formatAt(parsed ?? 0, t0SimMs);
  return value;
}

function formatComparedNumber(key: string, value: number, t0SimMs: number): string {
  if (key.endsWith('_pct')) return formatPercent(value);
  if (key === 'gap_pp') return `${trimDecimal(value, 3)} percentage points`;
  if (key.endsWith('_mbps')) return `${trimDecimal(value, 3)} Mbps`;
  if (key === 'retained_bytes') return `${formatMB(value)} MB`;
  if (key.endsWith('_ms')) {
    if (key === 'sim_ms' || key.endsWith('_sim_ms')) return formatAt(value, t0SimMs);
    return formatSecondsValue(value);
  }
  return trimDecimal(value, 3);
}

export function comparedEntries(
  compared: ComparedValues,
  t0SimMs: number,
): Array<{ key: string; label: string; value: string }> {
  return Object.entries(compared).map(([key, value]) => ({
    key,
    label: comparedValueLabel(key),
    value: formatComparedValue(key, value, t0SimMs),
  }));
}
