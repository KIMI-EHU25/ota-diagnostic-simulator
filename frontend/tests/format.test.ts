import { describe, expect, it } from 'vitest';
import {
  comparedEntries,
  formatAt,
  formatEta,
  formatMB,
  formatMbps,
  formatPercent,
  formatSecondsValue,
  formatStage,
  formatT,
  numeric,
  trimDecimal,
} from '@/format';

describe('format helpers', () => {
  it('uses engine decimals without rounding a real value away', () => {
    expect(formatPercent('50.000')).toBe('50 %');
    expect(formatPercent('64.375')).toBe('64.375 %');
    expect(formatPercent(0)).toBe('0 %');
    expect(trimDecimal(0.625)).toBe('0.625');
    expect(numeric('10.000')).toBe(10);
    expect(numeric('not-a-number')).toBeNull();
  });

  it('shows decimal MB, Mbps, seconds and virtual time with units', () => {
    expect(formatMB(500_000_000)).toBe('500');
    expect(formatMB(1_000_000_000)).toBe('1,000');
    expect(formatMB(6_250_000)).toBe('6.25');
    expect(formatMbps('0.000')).toBe('0');
    expect(formatMbps('10.000')).toBe('10');
    expect(formatSecondsValue(200_000)).toBe('200 s');
    expect(formatT(640_000, 40_000)).toBe('600 s');
    expect(formatAt(440_000, 40_000)).toBe('t = 400 s');
    expect(formatEta(200_000)).toBe('About 200 s of download left');
    expect(formatEta(1_000)).toBe('About 1 s of download left');
  });

  it('names stages and readable compared values', () => {
    expect(formatStage('DOWNLOADING')).toBe('Downloading');
    expect(formatStage('POST_INSTALL_CHECK')).toBe('Post-install check');
    expect(formatStage('SOME_NEW_STAGE')).toBe('Some new stage');
    const entries = comparedEntries(
      {
        retained_progress_pct: '75.000',
        gap_pp: '25.000',
        unchanged_elapsed_ms: 200000,
        throughput_mbps: '10.000',
        connected: true,
        last_report_sim_ms: 440000,
      },
      40000,
    );
    expect(Object.fromEntries(entries.map((entry) => [entry.key, entry.value]))).toEqual({
      retained_progress_pct: '75 %',
      gap_pp: '25 percentage points',
      unchanged_elapsed_ms: '200 s',
      throughput_mbps: '10 Mbps',
      connected: 'Yes',
      last_report_sim_ms: 't = 400 s',
    });
  });

  it('says in words how many reports a finding chose from, and from when to when', () => {
    const entries = comparedEntries(
      { reports_in_window: 42, first_report_sim_ms: 435000, last_report_sim_ms: 640000 },
      40000,
    );
    expect(entries.map(({ label, value }) => [label, value])).toEqual([
      ['Reports in window', '42'],
      ['First report', 't = 395 s'],
      ['Last report', 't = 600 s'],
    ]);
  });
});
