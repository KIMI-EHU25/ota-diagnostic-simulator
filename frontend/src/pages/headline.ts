import type { Assessment } from '@/diagnosis';
import type { VehicleEntry } from '@/components/MatrixTable';
import { countWord, formatPercent, numeric } from '@/format';

export interface Headline {
  title: string;
  subtitle: string;
}

function lastDisplayed(assessment: Assessment): number | null {
  const reading = assessment.ownerDisplay;
  return numeric(reading.state === 'current' ? reading.value : (reading.last?.value ?? null));
}

function allSame(values: Array<number | null>): number | null {
  if (values.length === 0 || values.some((value) => value === null)) return null;
  const first = values[0];
  if (first === null) return null;
  return values.every((value) => value === first) ? first : null;
}

const OUTCOME_WORDS: Record<string, string> = {
  failed: 'failed',
  ok: 'completed',
  unk: 'unconfirmed',
  none: 'other',
  high: 'with a finding',
  med: 'with a finding',
};

function endedHeadline(entries: readonly VehicleEntry[]): string | null {
  const kinds = entries.map((entry) => entry.assessment.conclusion.kind);
  const counts = new Map<string, number>();
  for (const kind of kinds) counts.set(kind, (counts.get(kind) ?? 0) + 1);
  if (counts.get('failed') === 1 && counts.get('ok') === 1 && counts.get('unk') === 1) {
    return 'One failed, one completed and one unconfirmed';
  }
  const order = ['failed', 'ok', 'unk'];
  const pieces: string[] = [];
  for (const kind of new Set([...order, ...counts.keys()])) {
    const count = counts.get(kind) ?? 0;
    if (count > 0) pieces.push(`${countWord(count)} ${OUTCOME_WORDS[kind] ?? kind}`);
  }
  if (pieces.length === 0) return null;
  return `At the end: ${pieces.join(', ')}`;
}

/**
 * The headline describes only what is true at this position. It is rebuilt from
 * observations and assessments, never from a vehicle code or a scenario name.
 */
export function buildHeadline(
  entries: readonly VehicleEntry[],
  ended: boolean,
  comparisonTitle: string,
  sameClock = true,
  totalVehicles = entries.length,
): Headline {
  const count = entries.length;
  const samePackage =
    count > 0 &&
    entries.every(
      (entry) =>
        entry.vehicle.vehicle.package_size_bytes === entries[0].vehicle.vehicle.package_size_bytes,
    );
  const subtitle =
    samePackage && sameClock
      ? 'Same package, same virtual clock. t counts from the start of each download.'
      : 'Each vehicle is shown from its own delivered reports. t counts from the start of each download.';

  if (count === 0) return { title: comparisonTitle, subtitle };

  if (ended) {
    const endedTitle = endedHeadline(entries);
    if (endedTitle) return { title: endedTitle, subtitle };
  }

  const displays = entries.map((entry) => lastDisplayed(entry.assessment));
  const sameDisplay = allSame(displays);
  const activeCodes = entries.map((entry) => {
    const active = entry.assessment.findings.find(
      (finding) => finding.status === 'OPEN' || finding.status === 'SUSPENDED',
    );
    return active?.code ?? null;
  });
  const activeCount = activeCodes.filter((code) => code !== null).length;
  const ownerLead =
    count === totalVehicles
      ? `All ${countWord(count)} owners`
      : `${count} of ${totalVehicles} owners`;
  const allDistinct =
    activeCount === count && new Set(activeCodes.filter((code) => code !== null)).size === count;

  if (sameDisplay !== null) {
    const shown = formatPercent(sameDisplay);
    if (activeCount === 0) {
      return {
        title: `${ownerLead} report ${shown}, and no finding is open.`,
        subtitle,
      };
    }
    if (allDistinct) {
      return {
        title: `${ownerLead} last saw ${shown}, under ${count === totalVehicles ? `${countWord(count)} different conditions` : 'different conditions'}`,
        subtitle,
      };
    }
    const findings =
      activeCount === 1 ? 'one finding open' : `${countWord(activeCount)} findings open`;
    return {
      title: `${ownerLead} last saw ${shown}, with ${findings}`,
      subtitle,
    };
  }

  return {
    title: `${countWord(count).replace(/^./, (c) => c.toUpperCase())} vehicles, compared from delivered reports`,
    subtitle,
  };
}
