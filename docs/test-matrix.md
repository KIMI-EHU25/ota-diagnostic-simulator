# R01 requirement-to-test matrix

Specification: `OTA_Acceptance_v1.txt` v1.0. Worker assignment R01 covers 27 IDs. Milestone
M1 has no database, HTTP API or browser. The Manager is the only role that can mark the
acceptance ledger PASS.

The Worker status column mirrors the `worker.status` values written to the acceptance ledger
for the R01 delivery. Exact commands, actual counts and log paths are recorded with that
review evidence rather than silently embedded here.

| ID | Worker status | Test(s) and focus |
|---|---|---|
| ENV-01 | BLOCKED | `test_environment.py::test_env_01_and_02_runtime_pins_and_locks_are_committed`, `test_env_01_toolchain_record_names_exact_available_versions_and_missing_dependencies`. Pins and exact host records committed. Node 22 and Docker Compose v2 are absent from this host; R01 says do not install system software. |
| ENV-02 | BLOCKED | `test_environment.py` lock/pin checks; `uv sync --frozen` executed. Clean `npm ci` on Node 22 could not be executed because Node 22 is absent. The installed Node 24 is rejected by the committed `engine-strict` pin and was not used as a substitute. |
| ISO-02 | READY | `test_boundaries.py::test_iso_02_evaluator_accepts_only_observed_history_policy_and_evaluation_time`, `test_iso_02_diagnostics_package_has_no_simulator_storage_or_web_dependencies`, `test_iso_02_future_samples_and_untyped_inputs_are_not_accepted`, `test_iso_02_engine_instance_can_be_created_from_policy_only`. |
| ISO-03 | READY | `test_boundaries.py::test_iso_03_identical_observed_fixture_is_byte_identical_under_different_hidden_metadata`, `test_iso_03_replay_observed_fixture_without_simulator_or_database_loaded`, `test_iso_03_identical_observables_with_different_private_outcomes_byte_identical`. A clean subprocess replays the checked-in observation fixture without loading the simulator or persistence. |
| ISO-07 | READY | `test_boundaries.py::test_iso_07_freshness_only_ages_by_virtual_time_and_never_resets_on_keepalive`, `test_iso_07_terminal_snapshot_stops_ageing_and_is_full`, `test_iso_07_mandatory_heartbeat_cadence_and_terminal_report_are_in_core_run`; `test_core_cases.py` terminal observations. |
| ISO-10 | READY | `test_boundaries.py::test_iso_10_unexpected_and_invalid_telemetry_fields_are_rejected`, `test_iso_10_diagnostic_input_schema_has_no_metadata_or_confidence_channel`, `test_observed_payload_admission_accepts_exact_and_rejects_extra`. |
| SIM-01 | READY | `test_simulation.py::test_sim_01_every_allowed_edge_is_accepted_and_representative_forbidden_edges_have_no_effect`, `test_sim_01_normal_private_path_contains_exact_sequence_in_order`. |
| SIM-02 | READY | `test_simulation.py::test_sim_02_transfer_paused_is_reserved_for_network_interruption_and_clock_keeps_running`, `test_sim_02_checkpoint_loss_uses_retry_wait_then_connecting_and_failure_has_a_reason`. |
| SIM-03 | READY | `test_simulation.py::test_sim_03_gates_hold_and_precheck_failure_cannot_transfer_or_verify` plus the transition-pair and watchdog tests. |
| SIM-06 | READY | `test_simulation.py::test_sim_06_integer_ticks_fixed_heartbeat_and_separate_utc_audit`; UTC journal in `composition/audit.py`. |
| SIM-07 | READY | `test_simulation.py::test_sim_07_phase_order_and_same_tick_final_byte_boundary`, `test_sim_07_phase_order_includes_delivery_and_evaluation`, `test_sim_07_valid_completion_wins_same_tick_watchdog_but_just_before_still_times_out`. |
| SIM-10 | READY | `test_simulation.py::test_sim_10_decimal_mbps_800_seconds_and_fractional_carry`. |
| SIM-11 | READY | `test_simulation.py::test_sim_11_counters_are_monotonic_and_final_partial_tick_is_capped`. |
| SIM-12 | READY | `test_simulation.py::test_sim_12_checkpoint_loss_example_is_exact`, `test_sim_02_checkpoint_loss_uses_retry_wait_then_connecting_and_failure_has_a_reason`. |
| SIM-13 | READY | `test_simulation.py::test_sim_13_invalid_numeric_inputs_and_speed_are_rejected_while_zero_is_valid`. |
| SIM-14 | READY | `test_simulation.py::test_sim_14_watchdog_and_independent_batch_tick_limit_and_hidden_failure`. |
| DEM-01 | READY | `test_core_cases.py::test_dem_01_four_core_cases_share_profile_and_400_second_checkpoint`; the same test also checks identical observable prefixes to t=400. Browser evidence for DEM-02..06 is not part of M1. |
| DIA-02 | READY | `test_thresholds_cadence.py::test_dia_02_stall_gap_resets_pending_window`, `test_dia_02_gap_under_stale_threshold_clears_pending_but_stale_starts_at_15s`, `test_dia_02_duplicate_and_reordered_inputs_do_not_change_results`, `test_dia_02_late_report_with_older_source_timestamp_cannot_reset_freshness`, `test_dia_02_paused_clock_replay_is_idempotent_and_requires_advancing_time`, `test_dia_13_excessive_retries_threshold_five_six_and_retry_windows_span_stages`. Retry windows span stages. Fleet association `SCN-09/10` is P1 and is not an M1 behavior. |
| DIA-03 | READY | `test_diagnostics_rules.py::test_dia_03_stale_opens_at_15_seconds_and_needs_two_fresh_reports_5s_apart`, `test_dia_03_expected_stream_start_and_independent_alternate_heartbeat_profile`. |
| DIA-04 | READY | `test_diagnostics_rules.py::test_dia_04_stall_opens_after_120_seconds_unchanged_and_clears_after_two_increases`, `test_dia_04_rollback_resets_pending_window_and_transfer_completion_clears`. |
| DIA-05 | READY | `test_diagnostics_rules.py::test_dia_05_low_throughput_opens_after_window_and_60_second_sustain_and_clears`, `test_dia_05_numeric_low_threshold_is_strict_and_zero_suppresses`; recovery threshold checks in `test_thresholds_cadence.py`. |
| DIA-06 | READY | `test_diagnostics_rules.py::test_dia_06_mismatch_opens_30_seconds_after_first_qualifying_sample_and_clears_at_15_seconds`, `test_dia_06_gap_threshold_is_strict_and_continuation_and_absolute_clear_are_required`. |
| DIA-07 | READY | `test_diagnostics_rules.py::test_dia_07_no_network_throughput_claim_in_inactive_transfer_stages` (four stage parameters), `test_dia_07_explicit_disconnection_suppresses_new_stall_until_connected_evidence_restarts`, `test_dia_07_terminal_failure_ends_unresolved_never_recovered`. |
| DIA-09 | READY | `test_diagnostics_rules.py::test_dia_09_stale_suspends_and_fresh_progress_recovers_only_from_new_evidence`, `test_dia_09_insufficient_follow_up_stays_suspended_then_resumes_same_occurrence`, `test_dia_09_terminal_unresolved_preserves_evidence_and_never_calls_absence_recovery`. |
| DIA-10 | READY | `test_diagnostics_rules.py::test_dia_10_summary_priority_and_two_sample_normal_rule`, `test_dia_10_recovery_is_a_lifecycle_event_not_a_finding_code`. |
| DIA-11 | READY | `test_diagnostics_rules.py::test_dia_11_evidence_grades_match_observations_and_never_use_percentages`; policy rule definitions in `diagnostic-policy.md`. |
| DIA-13 | READY | `test_thresholds_cadence.py::test_dia_13_*` (duration and clear boundaries at one tick before/at/after, strict/equal/clear threshold checks, cooldown, duplicates, reorder, stale, missing required fields via observation-schema tests). `test_boundaries.py` covers required-field rejection. |

## Commands

```bash
uv sync --frozen
./scripts/check-m1.sh
```

`scripts/check-m1.sh` runs the lock check, Ruff lint, Ruff format check and all tests. The
reviewer validates exact counts and environment limits in the current run log; they are not
embedded here so the matrix cannot silently go stale.
