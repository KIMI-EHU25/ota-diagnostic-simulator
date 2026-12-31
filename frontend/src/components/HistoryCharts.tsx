/**
 * Four charts on one virtual axis with one cursor.
 *
 * A curve goes from report to report.  It breaks where reports are missing or leave the value
 * out, and it ends with the last delivered report.  The cursor names what was reported in its
 * virtual second; it never gives a value for a second without a report.
 */

import {
  memo,
  useEffect,
  useId,
  useMemo,
  useState,
  type KeyboardEvent,
  type PointerEvent,
} from 'react';
import type { DeliveredReport, HistoryPoint, VehicleHistory } from '@/contracts';
import { formatAt, formatSecondsValue, tOf, trimDecimal } from '@/format';

type Value = (report: DeliveredReport) => number | null;
interface Curve {
  key: string;
  title: string;
  unit: string;
  value: Value;
}
const THROUGHPUT: Curve = {
  key: 'throughput',
  title: 'Throughput',
  unit: 'Mbps',
  value: (report) => Number(report.throughput_mbps),
};
const RECEIVED: Curve = {
  key: 'received',
  title: 'Received',
  unit: '%',
  value: (report) => (report.retained_bytes * 100) / report.package_size_bytes,
};
const DISPLAYED: Curve = {
  key: 'displayed',
  title: 'Displayed',
  unit: '%',
  value: (report) => Number(report.displayed_progress_pct),
};
const RETRIES: Curve = {
  key: 'retries',
  title: 'Retries',
  unit: '',
  value: (report) => report.retries,
};
const LATENCY: Curve = {
  key: 'latency',
  title: 'Latency',
  unit: 'ms',
  value: (report) => report.latency_ms,
};
const CURVES = [THROUGHPUT, RECEIVED, DISPLAYED, RETRIES, LATENCY];
interface ChartKind {
  title: string;
  axis: string;
  curves: readonly Curve[];
  top?: number;
}
const CHARTS: readonly ChartKind[] = [
  { title: 'Throughput', axis: 'Mbps', curves: [THROUGHPUT] },
  { title: 'Received and displayed progress', axis: '%', curves: [RECEIVED, DISPLAYED], top: 100 },
  { title: 'Retries so far', axis: 'count', curves: [RETRIES] },
  { title: 'Latency', axis: 'ms', curves: [LATENCY] },
];

const HEIGHT = 112;
const PAD = { left: 46, right: 12, top: 8, bottom: 20 };

/** A round number at or above `value`, so that the axis ends with one that can be read. */
function roundUp(value: number, least: number): number {
  const top = Math.max(value, least);
  const unit = 10 ** Math.floor(Math.log10(top));
  return unit * [1, 2, 4, 5, 10].find((step) => step * unit >= top)!;
}

function timeTicks(from: number, to: number, width: number): number[] {
  const step = roundUp((to - from) / Math.max(2, width / 110), 1);
  const ticks: number[] = [];
  for (let at = Math.ceil(from / step) * step; at <= to; at += step) ticks.push(at);
  return ticks;
}

export function valueText({ unit, value }: Curve, report: DeliveredReport): string {
  const found = value(report);
  if (found === null) return 'not reported';
  // Rounded down as everywhere: 100 % only when every byte is there.
  const shown = unit === '%' ? Math.floor(found * 1000 + 1e-6) / 1000 : found;
  return `${trimDecimal(shown, 3)}${unit === '' ? '' : ` ${unit}`}`;
}

export interface Readout {
  kind: 'report' | 'none' | 'left-out' | 'before';
  report: HistoryPoint | null;
  /** The last report that had arrived by then. */
  last: HistoryPoint | null;
}

/** What was reported in this virtual second.  Nothing is taken from a neighbour. */
export function readAt(points: readonly HistoryPoint[], simMs: number): Readout {
  let low = 0;
  let high = points.length;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (points[middle].source_sim_ms <= simMs) low = middle + 1;
    else high = middle;
  }
  const before = points[low - 1] ?? null;
  if (before === null) return { kind: 'before', report: null, last: null };
  if (before.source_sim_ms === simMs) return { kind: 'report', report: before, last: before };
  if ((points[low]?.left_out ?? 0) > 0) return { kind: 'left-out', report: null, last: before };
  let place = low - 1;
  while (place >= 0 && points[place].delivered_sim_ms > simMs) place -= 1;
  return { kind: 'none', report: null, last: points[place] ?? null };
}

function readoutNote({ kind, last }: Readout, simMs: number, t0: number): string {
  if (kind === 'before' || last === null) return 'No report had arrived by then.';
  if (kind === 'left-out')
    return `This page does not keep every report of this part, see below. The one kept before is from ${formatAt(last.source_sim_ms, t0)}.`;
  const age = formatSecondsValue(simMs - last.source_sim_ms);
  return kind === 'report'
    ? 'Reported in this second.'
    : `No report in this second. The last one was ${age} old then.`;
}

/** The parts of a curve that a line may join. */
function linesOf(points: readonly HistoryPoint[], value: Value): HistoryPoint[][] {
  const lines: HistoryPoint[][] = [];
  let open = false;
  for (const point of points) {
    if (value(point) === null) {
      open = false;
      continue;
    }
    if (!open || point.gap_before) lines.push([]);
    lines[lines.length - 1].push(point);
    open = true;
  }
  return lines;
}

interface Scale {
  width: number;
  from: number;
  to: number;
}
const xOf = ({ width, from, to }: Scale, simMs: number): number =>
  PAD.left + ((simMs - from) / Math.max(1, to - from)) * (width - PAD.left - PAD.right);
const yOf = (top: number, value: number): number =>
  PAD.top + (1 - value / top) * (HEIGHT - PAD.top - PAD.bottom);

/** Everything of a chart but the cursor, so that moving the cursor draws only the cursor. */
const ChartBody = memo(function ChartBody({
  chart,
  top,
  points,
  marks,
  scale,
  t0,
  silentFrom,
}: {
  chart: ChartKind;
  top: number;
  points: readonly HistoryPoint[];
  marks: readonly DeliveredReport[];
  scale: Scale;
  t0: number;
  /** Since then no report has come although one was expected. */
  silentFrom: number | null;
}) {
  const { width, from, to } = scale;
  // The same hatching as in the comparison; each drawing needs a name of its own for it.
  const hatch = `silent-${useId().replace(/[^a-zA-Z0-9_-]/g, '')}`;
  const x = (simMs: number) => Number(xOf(scale, simMs).toFixed(2));
  const y = (value: number) => Number(yOf(top, value).toFixed(2));
  return (
    <>
      {[0, top / 2, top].map((tick) => (
        <g key={tick}>
          <line x1={PAD.left} x2={width - PAD.right} y1={y(tick)} y2={y(tick)} className="grid" />
          <text x={PAD.left - 6} y={y(tick) + 4} textAnchor="end" className="tick">
            {trimDecimal(tick, 2)}
          </text>
        </g>
      ))}
      {timeTicks((from - t0) / 1000, (to - t0) / 1000, width).map((tick) => (
        <text
          key={tick}
          x={x(t0 + tick * 1000)}
          y={HEIGHT - 5}
          textAnchor="middle"
          className="tick"
        >
          {tick}
        </text>
      ))}
      {silentFrom !== null && (
        <>
          <defs>
            <pattern
              id={hatch}
              width="7"
              height="7"
              patternUnits="userSpaceOnUse"
              patternTransform="rotate(45)"
            >
              <line x1="0" y1="0" x2="0" y2="7" className="hatch-line" />
            </pattern>
          </defs>
          <rect
            x={x(silentFrom)}
            width={x(to) - x(silentFrom)}
            y={PAD.top}
            height={HEIGHT - PAD.top - PAD.bottom}
            fill={`url(#${hatch})`}
            data-silent
          />
        </>
      )}
      {marks.map((report) => (
        <g
          key={report.source_sequence}
          className="evidence-mark"
          data-mark={report.source_sequence}
        >
          <line
            x1={x(report.source_sim_ms)}
            x2={x(report.source_sim_ms)}
            y1={PAD.top}
            y2={HEIGHT - PAD.bottom}
          />
          {chart.curves.map(({ key, value }) => {
            const found = value(report);
            return found === null ? null : (
              <circle key={key} cx={x(report.source_sim_ms)} cy={y(found)} r="4" />
            );
          })}
        </g>
      ))}
      {chart.curves.map(({ key, value }) => (
        <g key={key} className={`curve curve-${key}`} data-curve={key}>
          {linesOf(points, value).map((line) =>
            line.length === 1 ? (
              <circle
                key={line[0].source_sequence}
                cx={x(line[0].source_sim_ms)}
                cy={y(value(line[0])!)}
                r="2.5"
              />
            ) : (
              <polyline
                key={line[0].source_sequence}
                points={line
                  .map((point) => `${x(point.source_sim_ms)},${y(value(point)!)}`)
                  .join(' ')}
              />
            ),
          )}
        </g>
      ))}
    </>
  );
});

/** The end of the vertical axis: fixed for percent, and otherwise a round number. */
function topOf(chart: ChartKind, points: readonly HistoryPoint[]): number {
  if (chart.top !== undefined) return chart.top;
  const values = points.flatMap((point) => chart.curves.map(({ value }) => value(point) ?? 0));
  return roundUp(Math.max(0, ...values), chart.curves[0] === RETRIES ? 2 : 1);
}

function Chart({
  cursor,
  report,
  ...body
}: {
  chart: ChartKind;
  points: readonly HistoryPoint[];
  marks: readonly DeliveredReport[];
  scale: Scale;
  t0: number;
  silentFrom: number | null;
  cursor: number | null;
  report: DeliveredReport | null;
}) {
  const { chart, points, scale, t0 } = body;
  const top = useMemo(() => topOf(chart, points), [chart, points]);
  return (
    <svg
      width={scale.width}
      height={HEIGHT}
      viewBox={`0 0 ${scale.width} ${HEIGHT}`}
      aria-hidden="true"
      data-chart={chart.curves[0].key}
    >
      <ChartBody top={top} {...body} />
      {cursor !== null && (
        <g className="cursor" data-cursor={tOf(cursor, t0)}>
          <line
            x1={xOf(scale, cursor)}
            x2={xOf(scale, cursor)}
            y1={PAD.top}
            y2={HEIGHT - PAD.bottom}
          />
          {report !== null &&
            chart.curves.map(({ key, value }) => {
              const at = value(report);
              return at === null ? null : (
                <circle key={key} cx={xOf(scale, cursor)} cy={yOf(top, at)} r="4" />
              );
            })}
        </g>
      )}
    </svg>
  );
}

/** The width of the place that the charts have; a fixed one where nothing can be measured. */
function useWidth(): [(element: HTMLDivElement | null) => void, number] {
  // The place comes with the first report, perhaps long after the page.
  const [element, setElement] = useState<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(720);
  useEffect(() => {
    if (element === null) return;
    const watcher = new ResizeObserver(([entry]) =>
      setWidth(Math.max(240, Math.floor(entry.contentRect.width))),
    );
    watcher.observe(element);
    return () => watcher.disconnect();
  }, [element]);
  return [setElement, width];
}

export function HistoryCharts({
  history,
  marks,
  nowSimMs,
  silent,
  t0SimMs: t0,
}: {
  history: VehicleHistory;
  /** Reports that an opened finding stands on, complete and not from the points. */
  marks: readonly DeliveredReport[];
  nowSimMs: number;
  /** True while the present state is not known for want of reports. */
  silent: boolean;
  t0SimMs: number;
}) {
  const { points } = history;
  const [ref, width] = useWidth();
  const [cursor, setCursor] = useState<number | null>(null);
  const first = points[0]?.source_sim_ms ?? 0;
  const last = points.at(-1)?.source_sim_ms ?? 0;
  const to = Math.max(first + 1000, silent ? nowSimMs : last);
  const scale = useMemo(() => ({ width, from: first, to }), [width, first, to]);
  if (points.length === 0) return <p className="muted">No report was delivered yet.</p>;

  const place = (simMs: number): void =>
    setCursor(Math.min(to, Math.max(first, Math.round(simMs / 1000) * 1000)));
  const point = (event: PointerEvent<HTMLElement>): void => {
    const box = event.currentTarget.getBoundingClientRect();
    const share = (event.clientX - box.left - PAD.left) / (width - PAD.left - PAD.right);
    place(first + share * (to - first));
  };
  const press = (event: KeyboardEvent): void => {
    const at = cursor ?? last;
    const report = (step: 1 | -1): number =>
      (step > 0
        ? points.find((one) => one.source_sim_ms > at)
        : points.filter((one) => one.source_sim_ms < at).at(-1)
      )?.source_sim_ms ?? at;
    const next = {
      ArrowLeft: event.shiftKey ? report(-1) : at - 1000,
      ArrowDown: event.shiftKey ? report(-1) : at - 1000,
      ArrowRight: event.shiftKey ? report(1) : at + 1000,
      ArrowUp: event.shiftKey ? report(1) : at + 1000,
      PageDown: at - 60_000,
      PageUp: at + 60_000,
      Home: first,
      End: to,
    }[event.key];
    if (event.key === 'Escape') setCursor(null);
    if (next === undefined) return;
    event.preventDefault();
    place(next);
  };

  const found = cursor === null ? null : readAt(points, cursor);
  const note = found === null || cursor === null ? '' : readoutNote(found, cursor, t0);
  const text = (curve: Curve): string =>
    found === null
      ? ''
      : found.report !== null
        ? valueText(curve, found.report)
        : found.kind === 'left-out'
          ? 'not kept here'
          : 'no report';
  const spoken =
    cursor === null
      ? 'No second is chosen.'
      : `${formatAt(cursor, t0)}. ${note}${
          found?.report
            ? ` ${CURVES.map((curve) => `${curve.title} ${text(curve)}`).join(', ')}.`
            : ''
        }`;

  return (
    <div className="charts">
      <div className="readout" data-readout={found?.kind ?? 'off'}>
        <p>
          <b>{cursor === null ? 'No second chosen' : formatAt(cursor, t0)}</b>{' '}
          <span className="sub">
            {cursor === null
              ? 'Point at a chart, or go to the charts with Tab and use the arrow keys.'
              : note}
          </span>
        </p>
        <dl>
          {CURVES.map((curve) => (
            <div key={curve.key} data-value={curve.key}>
              <dt>{curve.title}</dt>
              <dd>{cursor === null ? '–' : text(curve)}</dd>
            </div>
          ))}
        </dl>
      </div>
      <div
        ref={ref}
        className="chart-area"
        role="slider"
        tabIndex={0}
        aria-label="Virtual second for all four charts"
        aria-describedby="charts-keys"
        aria-valuemin={tOf(first, t0)}
        aria-valuemax={tOf(to, t0)}
        aria-valuenow={tOf(cursor ?? last, t0)}
        aria-valuetext={spoken}
        onPointerMove={point}
        onPointerDown={point}
        onPointerLeave={(event) => event.pointerType === 'mouse' && setCursor(null)}
        onKeyDown={press}
      >
        {CHARTS.map((chart) => (
          <figure key={chart.title}>
            <figcaption>
              <span>
                <b>{chart.title}</b>, {chart.axis}
              </span>
              {chart.curves.length > 1 && (
                <span className="legend">
                  <span className="lg lg-received">Received</span>
                  <span className="lg lg-owner">Displayed</span>
                </span>
              )}
            </figcaption>
            <Chart
              chart={chart}
              points={points}
              marks={marks}
              scale={scale}
              t0={t0}
              silentFrom={silent ? last : null}
              cursor={cursor}
              report={found?.report ?? null}
            />
          </figure>
        ))}
      </div>
      <p className="sub" id="charts-keys">
        All four charts have the same axis: virtual seconds since the first report of the download.
        Arrow keys move the cursor by one second, with Shift from report to report, Page Up and Page
        Down by a minute. A line is broken where reports are missing
        {silent && ', and hatching marks the time since the last report'}.
        {marks.length > 0 && ' Dotted lines mark the reports that the opened findings stand on.'}
      </p>
      <Limit history={history} />
      <PointTable points={points} t0={t0} />
    </div>
  );
}

const count = new Intl.NumberFormat('en-US');

/** What the charts leave out, and how far the history is read. */
function Limit({ history: { points, reports, read, events } }: { history: VehicleHistory }) {
  return (
    <>
      {read < events && (
        <p className="sub" role="status" data-reading>
          Reading the history: {count.format(read)} of {count.format(events)} events.
        </p>
      )}
      {points.length < reports && (
        <p className="sub" data-left-out={reports - points.length}>
          The charts show {count.format(points.length)} of {count.format(reports)} delivered
          reports. The smallest and largest values, both edges of every gap, each change of the
          stage and the reports that findings stand on are among them. The backend has all of them.
        </p>
      )}
    </>
  );
}

function PointTable({ points, t0 }: { points: readonly HistoryPoint[]; t0: number }) {
  const [open, setOpen] = useState(false);
  return (
    <details className="point-table" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>The same as a table</summary>
      {open && (
        <div className="table-scroll" role="region" aria-label="Reports as a table" tabIndex={0}>
          <table>
            <thead>
              <tr>
                <th scope="col">Time</th>
                {CURVES.map((curve) => (
                  <th scope="col" key={curve.key}>
                    {curve.title}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {points.map((point, index) => (
                <PointRow
                  key={point.source_sequence}
                  point={point}
                  before={points[index - 1]}
                  t0={t0}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </details>
  );
}

const PointRow = memo(function PointRow({
  point,
  before,
  t0,
}: {
  point: HistoryPoint;
  before: HistoryPoint | undefined;
  t0: number;
}) {
  return (
    <>
      {before !== undefined && (point.gap_before || point.left_out > 0) && (
        <tr className="between" data-between={point.gap_before ? 'gap' : 'left-out'}>
          <td colSpan={CURVES.length + 1}>
            {point.gap_before &&
              `Reports are missing between ${formatAt(before.source_sim_ms, t0)} and ${formatAt(point.source_sim_ms, t0)}. `}
            {point.left_out > 0 && `${point.left_out} delivered reports are not kept here.`}
          </td>
        </tr>
      )}
      <tr>
        <th scope="row">{formatAt(point.source_sim_ms, t0)}</th>
        {CURVES.map((curve) => (
          <td key={curve.key}>{valueText(curve, point)}</td>
        ))}
      </tr>
    </>
  );
});
