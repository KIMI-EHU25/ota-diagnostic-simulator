import { useId } from 'react';
import type { RecordedReport } from '@/contracts';
import { formatAt, formatPercent, tOf } from '@/format';

interface TraceChartProps {
  reports: readonly RecordedReport[];
  unknown: boolean;
  currentSimMs: number;
  axisMaxMs: number;
  t0SimMs: number;
  vehicleLabel: string;
}

const VIEW_W = 320;
const VIEW_H = 142;
const PAD = { left: 30, right: 8, top: 10, bottom: 23 };

function receivedPct(report: RecordedReport): number {
  return (report.retained_bytes * 100) / report.package_size_bytes;
}

function axisTicks(maxMs: number): number[] {
  const max = maxMs / 1000;
  if (max <= 0) return [0];
  const target = max / 3;
  const magnitude = 10 ** Math.floor(Math.log10(target));
  const factor = [1, 2, 5, 10].find((candidate) => candidate * magnitude >= target) ?? 10;
  const step = factor * magnitude;
  const ticks: number[] = [];
  for (let tick = 0; tick <= max + 1e-6; tick += step) ticks.push(tick);
  if (ticks.length === 0) ticks.push(0);
  return ticks;
}

function segmentsOf(reports: readonly RecordedReport[]): RecordedReport[][] {
  const segments: RecordedReport[][] = [];
  let previous: RecordedReport | null = null;
  for (const report of reports) {
    const continues =
      previous !== null &&
      report.source_sequence !== null &&
      previous.source_sequence !== null &&
      report.source_sequence === previous.source_sequence + 1;
    if (!continues) segments.push([]);
    segments[segments.length - 1].push(report);
    previous = report;
  }
  return segments;
}

function alternativeText(
  reports: readonly RecordedReport[],
  unknown: boolean,
  currentSimMs: number,
  t0SimMs: number,
  vehicleLabel: string,
): string {
  if (reports.length === 0) {
    return `${vehicleLabel}: no delivered report yet.`;
  }
  const first = reports[0];
  const last = reports[reports.length - 1];
  const parts = [
    `${vehicleLabel}: received progress from ${formatPercent(receivedPct(first))} at ${formatAt(first.source_sim_ms, t0SimMs)} to ${formatPercent(receivedPct(last))} at ${formatAt(last.source_sim_ms, t0SimMs)}.`,
    `Owner display from ${formatPercent(first.displayed_progress_pct)} to ${formatPercent(last.displayed_progress_pct)}.`,
  ];
  if (unknown && currentSimMs > last.source_sim_ms) {
    parts.push(
      `No report arrived after ${formatAt(last.source_sim_ms, t0SimMs)}; the state is unknown through ${formatAt(currentSimMs, t0SimMs)} (hatched).`,
    );
  }
  const gap = reports.find((report, index) => {
    const previous = reports[index - 1];
    return (
      index > 0 &&
      previous !== undefined &&
      report.source_sequence !== null &&
      previous.source_sequence !== null &&
      report.source_sequence !== previous.source_sequence + 1
    );
  });
  if (gap) parts.push('The line is broken where reports are missing.');
  return parts.join(' ');
}

export function TraceChart({
  reports,
  unknown,
  currentSimMs,
  axisMaxMs,
  t0SimMs,
  vehicleLabel,
}: TraceChartProps) {
  const hatchId = useId().replace(/[^a-zA-Z0-9_-]/g, '');
  const visible = reports.filter((report) => report.source_sim_ms >= t0SimMs);
  const axis = Math.max(1000, axisMaxMs);
  const alt = alternativeText(visible, unknown, currentSimMs, t0SimMs, vehicleLabel);
  const plotW = VIEW_W - PAD.left - PAD.right;
  const plotH = VIEW_H - PAD.top - PAD.bottom;
  const x = (simMs: number) => PAD.left + (tOf(simMs, t0SimMs) / (axis / 1000)) * plotW;
  const y = (pct: number) => PAD.top + ((100 - pct) / 100) * plotH;
  const ticks = axisTicks(axis);

  const segments = segmentsOf(visible);
  const lastReport = visible.length > 0 ? visible[visible.length - 1] : null;
  const hatchStart =
    unknown && lastReport ? Math.max(0, x(lastReport.source_sim_ms)) : unknown ? PAD.left : null;
  const hatchEnd = unknown
    ? Math.min(PAD.left + plotW, x(Math.min(currentSimMs, t0SimMs + axis)))
    : null;

  return (
    <figure className="trace">
      <svg
        viewBox={`0 0 ${VIEW_W} ${VIEW_H}`}
        role="img"
        aria-label={alt}
        preserveAspectRatio="xMidYMid meet"
      >
        <title>{alt}</title>
        <defs>
          <pattern
            id={`hatch-${hatchId}`}
            width="7"
            height="7"
            patternUnits="userSpaceOnUse"
            patternTransform="rotate(45)"
          >
            <line x1="0" y1="0" x2="0" y2="7" stroke="var(--hatch-ink)" strokeWidth="2" />
          </pattern>
        </defs>
        {[0, 50, 100].map((tick) => (
          <g key={tick}>
            <line
              x1={PAD.left}
              x2={PAD.left + plotW}
              y1={y(tick)}
              y2={y(tick)}
              stroke="var(--line)"
              strokeWidth="1"
            />
            <text x={PAD.left - 5} y={y(tick) + 3} textAnchor="end" className="trace-tick">
              {tick}
            </text>
          </g>
        ))}
        {ticks.map((tick) => (
          <text
            key={tick}
            x={PAD.left + (tick / (axis / 1000)) * plotW}
            y={VIEW_H - 6}
            textAnchor={tick === 0 ? 'start' : 'middle'}
            className="trace-tick"
          >
            {tick}
          </text>
        ))}
        {unknown && hatchStart !== null && hatchEnd !== null && hatchEnd > hatchStart && (
          <rect
            x={hatchStart}
            y={PAD.top}
            width={hatchEnd - hatchStart}
            height={plotH}
            fill={`url(#hatch-${hatchId})`}
            className="trace-hatch"
          >
            <title>Unknown period: no current report</title>
          </rect>
        )}
        {segments.map((segment, index) => {
          const receivedPoints = segment
            .map((report) => `${x(report.source_sim_ms)},${y(receivedPct(report))}`)
            .join(' ');
          const ownerPoints = segment
            .map(
              (report) => `${x(report.source_sim_ms)},${y(Number(report.displayed_progress_pct))}`,
            )
            .join(' ');
          return (
            <g key={index}>
              {segment.length > 1 && (
                <>
                  <polyline
                    points={receivedPoints}
                    fill="none"
                    stroke="var(--received)"
                    strokeWidth="5"
                    strokeLinejoin="round"
                    strokeLinecap="round"
                  />
                  <polyline
                    points={ownerPoints}
                    fill="none"
                    stroke="var(--owner)"
                    strokeWidth="1.7"
                    strokeLinejoin="round"
                    strokeLinecap="round"
                  />
                </>
              )}
              {segment.length === 1 && (
                <circle
                  cx={x(segment[0].source_sim_ms)}
                  cy={y(receivedPct(segment[0]))}
                  r="3.5"
                  fill="var(--received)"
                />
              )}
            </g>
          );
        })}
        {lastReport && (
          <circle
            cx={x(lastReport.source_sim_ms)}
            cy={y(receivedPct(lastReport))}
            r="3"
            fill="var(--received)"
          />
        )}
      </svg>
      <figcaption className="vh">{alt}</figcaption>
    </figure>
  );
}
