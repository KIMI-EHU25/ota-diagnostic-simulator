/**
 * The whole run of one vehicle, in a limited space.
 *
 * Every delivered report passes here once, in its order.  What the page keeps are reports as
 * they came; a report is kept or left out, and none is made from several.  When there are too
 * many, those stay that say something:
 *   the smallest and the largest value of each curve, both edges of each gap, the first report
 *   of each stage, the reports that a finding refers to, the newest ones, and from the rest
 *   the local extremes.
 * A report that a finding refers to is kept as a whole beside the points; when it has passed
 * already it is asked for again.
 */

import type {
  DeliveredReport,
  HistoryPoint,
  LogLine,
  StageEntry,
  VehicleHistory,
} from '@/contracts';

export const HISTORY = {
  points: 1200,
  /** Reducing makes room for a while, so that it is not needed with every report. */
  reducedTo: 900,
  /** The newest reports stay: a finding that opens now refers to them. */
  newest: 250,
  log: 500,
  /** One place in the list of events is remembered for so many reports. */
  placeEvery: 100,
} as const;

const CURVES: readonly ((report: DeliveredReport) => number | null)[] = [
  (report) => Number(report.throughput_mbps),
  (report) => report.retained_bytes / report.package_size_bytes,
  (report) => Number(report.displayed_progress_pct),
  (report) => report.retries,
  (report) => report.latency_ms,
];

/** The places of the smallest and the largest value of a curve between two places. */
function extremes(
  points: readonly HistoryPoint[],
  places: readonly number[],
  curve: (report: DeliveredReport) => number | null,
): number[] {
  let low = -1;
  let high = -1;
  for (const place of places) {
    const value = curve(points[place]);
    if (value === null) continue;
    if (low < 0 || value < curve(points[low])!) low = place;
    if (high < 0 || value > curve(points[high])!) high = place;
  }
  return low < 0 ? [] : [low, high];
}

/** Leave points out until at most `target` are left.  The order and every kept value stay. */
export function reducePoints(
  points: readonly HistoryPoint[],
  needed: ReadonlySet<number>,
  target: number = HISTORY.reducedTo,
  newest: number = HISTORY.newest,
): HistoryPoint[] {
  const last = points.length - 1;
  if (points.length <= target) return [...points];
  /** Why a place is kept: the smaller the number, the later it is given up. */
  const why = new Map<number, number>();
  const keep = (place: number, reason: number): void => {
    if (place >= 0 && reason < (why.get(place) ?? Infinity)) why.set(place, reason);
  };
  const all = points.map((_, place) => place);
  keep(0, 0);
  keep(last, 0);
  for (const curve of CURVES) for (const place of extremes(points, all, curve)) keep(place, 0);
  points.forEach((point, place) => {
    if (point.gap_before) {
      keep(place, 1);
      keep(place - 1, 1);
    }
    if (place > 0 && point.reported_stage !== points[place - 1].reported_stage) {
      keep(place, 1);
      keep(place - 1, 2);
    }
    if (needed.has(point.source_sequence)) keep(place, 1);
    if (place > last - newest) keep(place, 3);
  });
  let kept: number[];
  if (why.size >= target) {
    kept = [...why.keys()]
      .sort((a, b) => why.get(a)! - why.get(b)! || b - a)
      .slice(0, target)
      .sort((a, b) => a - b);
  } else {
    const rest = all.filter((place) => !why.has(place));
    const [throughput, , , , latency] = CURVES;
    const size = Math.ceil(rest.length / Math.max(1, Math.floor((target - why.size) / 4)));
    for (let from = 0; from < rest.length; from += size) {
      const part = rest.slice(from, from + size);
      for (const curve of [throughput, latency])
        for (const place of extremes(points, part, curve)) keep(place, 4);
    }
    // What room is left goes evenly to the others.
    const others = rest.filter((place) => !why.has(place));
    const step = Math.ceil(others.length / Math.max(1, target - why.size));
    others.forEach((place, index) => index % step === 0 && why.size < target && keep(place, 5));
    kept = [...why.keys()].sort((a, b) => a - b);
  }
  return kept.map((place, index) => {
    let { gap_before, left_out } = points[place];
    for (let before = (kept[index - 1] ?? -1) + 1; before < place; before += 1) {
      // Without the edge of a gap nobody knows where it was, so no line crosses that part.
      gap_before ||= points[before].gap_before;
      left_out += points[before].left_out + 1;
    }
    return { ...points[place], gap_before, left_out };
  });
}

/** Reports that pass often and say nothing new are the first that the log gives up. */
function isRoutine(lines: readonly LogLine[], place: number): boolean {
  const line = lines[place];
  return (
    line.event_type === 'TELEMETRY_RECEIVED' &&
    line.payload.terminal_report !== true &&
    (place === 0 || lines[place - 1].stage === line.stage)
  );
}

export class History {
  private points: HistoryPoint[] = [];
  private stages: StageEntry[] = [];
  private log: LogLine[] = [];
  private logLeftOut = 0;
  private reports = 0;
  private read = 0;
  private lastSequence: number | null = null;
  /** The newest reports as they came, for a finding that opens now. */
  private arrived = new Map<number, DeliveredReport>();
  private evidence = new Map<number, DeliveredReport>();
  private needed: ReadonlySet<number> = new Set();
  /** Asked for, and the server does not have them. */
  private absent = new Set<number>();
  /** Where in the list of events some reports are, so that one can be asked for again. */
  private places: { sequence: number; after: number }[] = [];

  add(event: Omit<LogLine, 'stage'>, report: DeliveredReport | null): void {
    this.read = event.event_id;
    if (report !== null) this.addReport(report, event.event_id);
    const stage = this.stages.at(-1)?.stage ?? null;
    this.log = [...this.log, { ...event, stage }];
    if (this.log.length > HISTORY.log) {
      const routine = this.log.findIndex((_, place) => isRoutine(this.log, place));
      this.log.splice(Math.max(0, routine), 1);
      this.logLeftOut += 1;
    }
  }

  private addReport(report: DeliveredReport, eventId: number): void {
    const before = this.lastSequence;
    if (this.reports % HISTORY.placeEvery === 0)
      this.places.push({ sequence: report.source_sequence, after: eventId - 1 });
    this.reports += 1;
    this.lastSequence = report.source_sequence;
    const gap = before !== null && report.source_sequence !== before + 1;
    this.points = [...this.points, { ...report, gap_before: gap, left_out: 0 }];
    if (this.points.length > HISTORY.points) this.points = reducePoints(this.points, this.needed);
    if (this.stages.at(-1)?.stage !== report.reported_stage)
      this.stages = [
        ...this.stages,
        { stage: report.reported_stage, sim_ms: report.source_sim_ms },
      ];
    this.arrived.set(report.source_sequence, report);
    if (this.arrived.size > HISTORY.newest) this.arrived.delete(this.arrived.keys().next().value!);
    if (this.needed.has(report.source_sequence)) this.addEvidence(report);
  }

  /** The reports that the findings refer to now.  The answer: those that have to be asked for. */
  refer(sequences: Iterable<number>): number[] {
    this.needed = new Set(sequences);
    const missing: number[] = [];
    if ([...this.evidence.keys()].some((sequence) => !this.needed.has(sequence)))
      this.evidence = new Map([...this.evidence].filter(([sequence]) => this.needed.has(sequence)));
    for (const sequence of this.needed) {
      if (this.evidence.has(sequence)) continue;
      const report = this.arrived.get(sequence);
      if (report !== undefined) this.addEvidence(report);
      else if (sequence <= (this.lastSequence ?? 0) && !this.absent.has(sequence))
        missing.push(sequence);
    }
    return missing.sort((a, b) => a - b);
  }

  /** These were passed in the answer of the server; those without a report are not there. */
  notThere(sequences: readonly number[]): void {
    for (const sequence of sequences) if (!this.evidence.has(sequence)) this.absent.add(sequence);
  }

  /** The event after which the report with this number can be found. */
  placeOf(sequence: number): number {
    return this.places.filter((place) => place.sequence <= sequence).at(-1)?.after ?? 0;
  }

  /** A complete report from the server for a finding.  It also gets its place on the charts. */
  addEvidence(report: DeliveredReport): void {
    const { source_sequence: sequence } = report;
    if (!this.needed.has(sequence)) return;
    this.evidence = new Map(this.evidence).set(sequence, report);
    const next = this.points.findIndex((point) => point.source_sequence >= sequence);
    if (next < 0 || this.points[next].source_sequence === sequence) return;
    const after = this.points[next];
    const before = this.points[next - 1]?.source_sequence ?? 0;
    const left = Math.min(after.left_out - 1, sequence - before - 1);
    this.points = [
      ...this.points.slice(0, next),
      { ...report, gap_before: after.gap_before, left_out: left },
      { ...after, left_out: after.left_out - 1 - left },
      ...this.points.slice(next + 1),
    ];
    if (this.points.length > HISTORY.points) this.points = reducePoints(this.points, this.needed);
  }

  view(events: number): VehicleHistory {
    return {
      points: this.points,
      reports: this.reports,
      stages: this.stages,
      log: this.log,
      log_left_out: this.logLeftOut,
      evidence: this.evidence,
      read: this.read,
      events,
    };
  }
}
