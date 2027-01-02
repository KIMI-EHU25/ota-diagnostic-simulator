/** Answers as `GET /sessions` and `GET /overview` give them. */

export const ID = (n: number): string => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`;

export function session(n: number, change: Record<string, unknown> = {}) {
  return {
    id: ID(n),
    vehicle_id: ID(900 + n),
    synthetic_code: `SYN-VEHICLE${n}`,
    vehicle_profile: 'synthetic',
    starting_version: 'SYN-1.4.0',
    target_version: 'SYN-1.5.0',
    runner_state: 'FINISHED',
    pause_reason: null,
    speed: 60,
    requested_speed: 60,
    achieved_speed: null,
    sim_ms: 1_095_000,
    last_event_id: 5,
    event_numbering: 'public-1',
    observed_outcome: 'COMPLETED',
    duplicate_count: 0,
    late_count: 0,
    policy_hash: 'a'.repeat(64),
    engine_version: '0.2.0',
    created_at: '2027-01-01T10:00:00Z',
    started_at: '2027-01-01T10:00:01Z',
    finished_at: '2027-01-01T10:20:00Z',
    ...change,
  };
}

/** The example of the contract: 3 completed, 1 failed, 2 unconfirmed, 1 cancelled. */
export function overview(change: Record<string, unknown> = {}) {
  return {
    as_of: '2027-01-01T10:00:00Z',
    vehicles: 6,
    sessions: {
      total: 7,
      created: 0,
      running: 0,
      paused: 0,
      completed: 3,
      failed: 1,
      unconfirmed: 2,
      cancelled: 1,
    },
    rates: { denominator: 4, completed_pct: '75.0', failed_pct: '25.0' },
    durations: { sample: 2, left_out: 1, median_ms: 1_055_000, p95_ms: 1_200_000 },
    open_findings: {
      total: 1,
      critical: 0,
      high: 1,
      medium: 0,
      low: 0,
      items: [
        {
          session_id: ID(4),
          synthetic_code: 'SYN-VEHICLE4',
          code: 'DOWNLOAD_STALLED',
          severity: 'HIGH',
          detected_sim_ms: 560_000,
        },
      ],
    },
    recent: [7, 6, 5, 4, 3, 2, 1].map((n) => session(n)),
    ...change,
  };
}
