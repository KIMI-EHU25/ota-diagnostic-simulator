import type { Scenario, ScenarioConfig, Speed } from './api';

/** One stretch of virtual time, counted from the start of the download. */
export interface Step {
  from: number;
  /** Null when it happens at one moment. */
  to: number | null;
  kind: 'stage' | 'fault' | 'end';
  text: string;
}
export interface Preview {
  steps: readonly Step[];
  /** Virtual time before the download begins. */
  before: number;
  end: number;
  /** The preset has settings that are not described here. */
  incomplete: boolean;
}

const mb = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 });

/** What the simulation will do, worked out from the preset alone. */
export function previewOf(config: ScenarioConfig): Preview {
  const { faults } = config;
  const before =
    config.idle_ms + config.update_available_ms + config.precheck_ms + config.connecting_ms;
  const size = mb.format(config.package_size_bytes / 1_000_000);
  const seconds = (config.package_size_bytes * 8) / (Number(config.bandwidth_mbps) * 1_000_000);
  const download = Math.ceil(seconds) * 1000;
  const steps: Step[] = [
    {
      from: -before,
      to: 0,
      kind: 'stage',
      text: 'The vehicle learns of the update, checks itself and connects.',
    },
  ];
  const freeze = faults.transfer_freeze;
  const stops = freeze !== null && freeze.at_download_ms < download;
  steps.push({
    from: 0,
    to: stops ? freeze.at_download_ms : download,
    kind: 'stage',
    text: `Download of ${size} MB at ${Number(config.bandwidth_mbps)} Mbps.`,
  });
  let end: number;
  if (stops) {
    end = freeze.at_download_ms + freeze.timeout_ms;
    steps.push(
      {
        from: freeze.at_download_ms,
        to: end,
        kind: 'fault',
        text: 'No byte arrives any more. The vehicle is connected and keeps reporting.',
      },
      {
        from: end,
        to: null,
        kind: 'end',
        text: `The vehicle gives up after ${freeze.timeout_ms / 1000} s without progress: the update fails.`,
      },
    );
  } else {
    let at = download;
    for (const [length, text] of [
      [config.verification_ms, 'The vehicle verifies the package.'],
      [config.ready_hold_ms, 'Ready to install.'],
      [config.installation_ms, 'Installation.'],
      [config.post_install_check_ms, 'Check after the installation.'],
    ] as const) {
      steps.push({ from: at, to: at + length, kind: 'stage', text });
      at += length;
    }
    end = at;
    steps.push({ from: end, to: null, kind: 'end', text: 'The update is complete.' });
  }
  const display = faults.display_freeze;
  if (display !== null)
    steps.push({
      from: display.at_download_ms,
      to: display.until_download_ms,
      kind: 'fault',
      text: `The owner display stays at ${Number(display.frozen_pct)} %, while the download goes on.`,
    });
  const silence = faults.telemetry_suppression;
  if (silence !== null)
    steps.push({
      from: silence.after_download_ms,
      to: silence.resume_at_download_ms ?? end,
      kind: 'fault',
      text:
        silence.resume_at_download_ms === null
          ? 'No report arrives any more. The update goes on unseen.'
          : 'No report arrives. The update goes on unseen until the reports come back.',
    });
  return {
    steps: steps.sort((a, b) => a.from - b.from || (a.kind === 'fault' ? 1 : -1)),
    before,
    end,
    incomplete:
      faults.network_outages.length > 0 ||
      faults.checkpoint_losses.length > 0 ||
      faults.verification_failure ||
      faults.post_install_check_failure,
  };
}

/** How long that is on the clock on the wall. */
export function clockTime({ before, end }: Preview, speed: Speed): string {
  if (speed === 'instant') return 'as fast as this computer can';
  const seconds = Math.round((before + end) / 1000 / speed);
  return seconds < 120 ? `about ${seconds} s` : `about ${Math.round(seconds / 60)} minutes`;
}

/** One choice of the lab; the variant of a preset is an option of it. */
export interface Preset {
  slug: string;
  name: string;
  scenario: Scenario;
  recovery: Scenario | null;
}
const CORE = ['healthy', 'actual_stall', 'stale_display', 'missing_telemetry'];
const RECOVERY = '_recovery';
/** The preset that "Launch Demo Scenario" shows. */
export const DEMO_PRESET = 'actual_stall';

/** The four core presets in their order; `04 A Actual transfer stall` is called `A Actual …`. */
export function presetsOf(scenarios: readonly Scenario[]): Preset[] {
  const newest = (slug: string) =>
    scenarios
      .filter((one) => one.slug === slug)
      .sort((a, b) => b.version - a.version)
      .at(0);
  return CORE.flatMap((slug) => {
    const scenario = newest(slug);
    if (scenario === undefined) return [];
    const name = scenario.title.replace(/^\d+\s+/, '');
    return [{ slug, name, scenario, recovery: newest(slug + RECOVERY) ?? null }];
  });
}
