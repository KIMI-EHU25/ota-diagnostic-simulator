"""Recorded values against independent engine work: checkpoints, end, history and order.

The decoder below reads the committed recording the way a playback source would: it joins the
static finding catalog, the per-step finding values and the diagnostic events, and expands the
text table. The expanded result is compared with a fresh diagnostic evaluation of the same
engine observations, never with a value typed into the recording.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.engine import DiagnosticEngine, evaluate
from ota_sim.diagnostics.policy import load_default_policy
from ota_sim.simulation.scenarios import core_config

ROOT = Path(__file__).resolve().parents[2]
RECORDING = ROOT / "frontend" / "public" / "recording"
CASES = ("actual_stall", "stale_display", "missing_telemetry")
T0 = 40_000
STEP = 5_000
END_T = 1055
CHECKPOINTS = (0, 400, 600, 1055)


@pytest.fixture(scope="module")
def recording() -> dict[str, dict]:
    return {
        name: json.loads((RECORDING / name).read_bytes()) for name in ("part-1.json", "part-2.json")
    }


@pytest.fixture(scope="module")
def engine_runs() -> dict[str, object]:
    return {
        case: HeadlessRunner(core_config(case), policy=load_default_policy()).run()
        for case in CASES
    }


# ----------------------------------------------------------------------------- decoder


def _texts(recording: dict[str, dict]) -> list[str]:
    return recording["part-1.json"]["texts"] + recording["part-2.json"]["texts"]


def _catalog(recording: dict[str, dict]) -> list[dict]:
    return recording["part-1.json"]["findings"] + recording["part-2.json"]["findings"]


def _codes(recording: dict[str, dict]) -> list[str]:
    return [vehicle["synthetic_code"] for vehicle in recording["part-1.json"]["vehicles"]]


def _steps(recording: dict[str, dict]) -> list[dict]:
    return recording["part-1.json"]["steps"] + recording["part-2.json"]["steps"]


def _events(recording: dict[str, dict]) -> list[dict]:
    return recording["part-1.json"]["events"] + recording["part-2.json"]["events"]


def _reports(recording: dict[str, dict]) -> list[dict]:
    return recording["part-1.json"]["reports"] + recording["part-2.json"]["reports"]


def _decode_event(event: dict, texts: list[str]) -> dict:
    evidence = event["evidence"]
    return {
        "event_index": event["event_index"],
        "event_type": event["event_type"],
        "sim_ms": event["sim_ms"],
        "code": event["code"],
        "occurrence_id": event["occurrence_id"],
        "status_after": event["status_after"],
        "evidence": {
            "phase": evidence["phase"],
            "sim_ms": evidence["sim_ms"],
            "sample_refs": evidence["sample_refs"],
            "compared_values": dict(evidence["compared_values"]),
            "threshold": texts[evidence["threshold"]],
            "reason": evidence["reason"],
        },
    }


def _decode_result(recording: dict[str, dict], t: int, vehicle_index: int) -> dict:
    """Expand the recording at one five-second step into an engine DiagnosticResult shape."""

    texts = _texts(recording)
    catalog = _catalog(recording)
    codes = _codes(recording)
    code = codes[vehicle_index]
    sim_ms = T0 + t * 1000
    step = next(step for step in _steps(recording) if step["t"] == t)
    occurrences = {finding["occurrence_id"]: finding["synthetic_code"] for finding in catalog}
    assert len(occurrences) == len(catalog)
    events = [
        _decode_event(event, texts)
        for event in _events(recording)
        if event["sim_ms"] <= sim_ms and occurrences[event["occurrence_id"]] == code
    ]
    findings = []
    for values in step["results"][vehicle_index]["findings"]:
        definition = catalog[values["finding"]]
        assert definition["synthetic_code"] == code
        findings.append(
            {
                "occurrence_id": definition["occurrence_id"],
                "code": definition["code"],
                "scope": definition["scope"],
                "classification": definition["classification"],
                "severity": definition["severity"],
                "evidence_grade": definition["evidence_grade"],
                "status": values["status"],
                "status_reason": (
                    None if values["status_reason"] is None else texts[values["status_reason"]]
                ),
                "first_seen_sim_ms": definition["first_seen_sim_ms"],
                "detected_sim_ms": definition["detected_sim_ms"],
                "last_seen_sim_ms": values["last_seen_sim_ms"],
                "resolved_sim_ms": values["resolved_sim_ms"],
                "resolution": values["resolution"],
                "sample_refs": values["sample_refs"],
                "compared_values": dict(values["compared_values"]),
                "threshold": texts[definition["threshold"]],
                "suggested_next_check": texts[definition["suggested_next_check"]],
                "uncertainty": texts[definition["uncertainty"]],
                "policy_version": recording["part-1.json"]["policy_version"],
                "policy_hash": recording["part-1.json"]["policy_hash"],
                "evidence_history": [
                    event["evidence"]
                    for event in events
                    if event["occurrence_id"] == definition["occurrence_id"]
                ],
            }
        )
    result = step["results"][vehicle_index]
    return {
        "evaluation_sim_ms": sim_ms,
        "policy_version": recording["part-1.json"]["policy_version"],
        "policy_hash": recording["part-1.json"]["policy_hash"],
        "summary": result["summary"],
        "summary_detail": texts[result["summary_detail"]],
        "summary_evidence_grade": result["summary_evidence_grade"],
        "fresh_valid_samples": result["fresh_valid_samples"],
        "findings": findings,
        "events": events,
        "assessment": result["assessment"],
        "checks": [{**check, "reason": texts[check["reason"]]} for check in result["checks"]],
        "suspended": list(result["suspended"]),
    }


def _vehicle_with_finding(recording: dict[str, dict], t: int, code: str) -> tuple[int, dict]:
    for index in range(3):
        result = _decode_result(recording, t, index)
        if any(finding["code"] == code for finding in result["findings"]):
            return index, result
    raise AssertionError(f"no vehicle has finding {code} at t={t}")


def _last_report(recording: dict[str, dict], vehicle_index: int, t: int) -> dict:
    code = _codes(recording)[vehicle_index]
    delivered_by = T0 + t * 1000
    rows = [
        report
        for report in _reports(recording)
        if report["synthetic_code"] == code and report["delivered_sim_ms"] <= delivered_by
    ]
    assert rows
    return max(rows, key=lambda report: (report["delivered_sim_ms"], report["source_sequence"]))


def _match_case_vehicle(recording: dict[str, dict], cases: dict[str, object], t: int) -> dict:
    """Find each case's vehicle by its independent engine result, never by a field or name."""

    policy = load_default_policy()
    per_vehicle = [_decode_result(recording, t, index) for index in range(3)]
    mapping: dict[str, int] = {}
    for case in CASES:
        expected = evaluate(cases[case].observations, policy, T0 + t * 1000).model_dump(mode="json")
        matches = [index for index, result in enumerate(per_vehicle) if result == expected]
        assert len(matches) == 1, f"{case} at t={t} matched {matches}"
        mapping[case] = matches[0]
    return mapping


# ------------------------------------------------------------------- engine equivalence


def test_values_at_400_600_and_end_equal_an_independent_engine_evaluation(
    recording: dict[str, dict], engine_runs: dict[str, object]
) -> None:
    policy = load_default_policy()
    for t in (400, 600, END_T):
        per_vehicle = [_decode_result(recording, t, index) for index in range(3)]
        for case in CASES:
            expected = evaluate(engine_runs[case].observations, policy, T0 + t * 1000)
            matches = [
                index
                for index, result in enumerate(per_vehicle)
                if result == expected.model_dump(mode="json")
            ]
            # At 400 s all three vehicles report the same state, so every vehicle matches;
            # at 600 s and at the end each result identifies exactly one vehicle.
            assert matches, f"{case} at t={t} matched {matches}"
            if t != 400:
                assert len(matches) == 1, f"{case} at t={t} matched {matches}"


def test_every_five_second_step_equals_a_fresh_engine_replay(
    recording: dict[str, dict], engine_runs: dict[str, object]
) -> None:
    policy = load_default_policy()
    for case in CASES:
        engine = DiagnosticEngine(policy)
        for t in range(0, END_T + 1, 5):
            expected = engine.evaluate(engine_runs[case].observations, T0 + t * 1000)
            per_vehicle = [_decode_result(recording, t, index) for index in range(3)]
            expected_dump = expected.model_dump(mode="json")
            matches = [index for index, result in enumerate(per_vehicle) if result == expected_dump]
            # Before the three conditions diverge all three vehicles equal the common result.
            assert matches, f"{case} at t={t} matched {matches}"


def test_recorded_reports_are_exactly_the_delivered_engine_observations(
    recording: dict[str, dict], engine_runs: dict[str, object]
) -> None:
    reports = _reports(recording)
    codes = _codes(recording)
    report_fields = (
        "source_sequence",
        "source_sim_ms",
        "delivered_sim_ms",
        "heartbeat",
        "terminal_report",
        "reported_stage",
        "retained_bytes",
        "package_size_bytes",
        "displayed_progress_pct",
        "throughput_mbps",
        "connected",
        "retries",
        "latency_ms",
        "storage_available_bytes",
        "reported_version",
        "target_version",
        "failure_code",
    )
    assert len(reports) == 434
    assert [report["delivered_sim_ms"] for report in reports] == sorted(
        report["delivered_sim_ms"] for report in reports
    )
    for case in CASES:
        expected = []
        for observed in engine_runs[case].observations:
            if observed.delivered_sim_ms < T0:
                continue
            dump = observed.model_dump(mode="json")
            expected.append({field: dump[field] for field in report_fields})
        recorded_per_vehicle = {
            code: [
                {field: report[field] for field in report_fields}
                for report in reports
                if report["synthetic_code"] == code
            ]
            for code in codes
        }
        matches = [code for code, rows in recorded_per_vehicle.items() if rows == expected]
        assert len(matches) == 1, case

    first = reports[0]
    assert first["delivered_sim_ms"] == first["source_sim_ms"] == T0
    assert first["reported_stage"] == "DOWNLOADING"
    assert first["heartbeat"] is True
    assert all(report["source_sim_ms"] >= T0 for report in reports)
    assert all((report["delivered_sim_ms"] - T0) % STEP == 0 for report in reports)


# ------------------------------------------------------------------ exact checkpoint values


def test_600_second_checkpoint_shows_the_three_required_conditions(
    recording: dict[str, dict],
) -> None:
    sim_ms = T0 + 600_000

    # At 400 s the three vehicles report the same values and no finding is open.
    for index in range(3):
        result = _decode_result(recording, 400, index)
        assert result["findings"] == []
        assert result["summary"] == "NORMAL_OPERATION"
        last = _last_report(recording, index, 400)
        assert last["delivered_sim_ms"] == T0 + 400_000
        assert last["retained_bytes"] == 500_000_000
        assert last["displayed_progress_pct"] == "50.000"
        assert last["throughput_mbps"] == "10.000"
        assert last["reported_stage"] == "DOWNLOADING"

    stall_index, stall = _vehicle_with_finding(recording, 600, "DOWNLOAD_STALLED")
    stale_index, stale = _vehicle_with_finding(recording, 600, "PROGRESS_REPORTING_MISMATCH")
    missing_index, missing = _vehicle_with_finding(recording, 600, "TELEMETRY_STALE")
    assert len({stall_index, stale_index, missing_index}) == 3

    # Every vehicle still shows 50 % to its owner at the barrier.
    for index in range(3):
        assert _last_report(recording, index, 600)["displayed_progress_pct"] == "50.000"

    # Download stalled: 50 % displayed, 500 MB, 0 Mbps; report age 0 s; since 400 s, detected 520 s.
    assert stall["summary"] == "ABNORMAL_OBSERVATION"
    stall_finding = stall["findings"][0]
    assert stall_finding["status"] == "OPEN"
    assert stall_finding["first_seen_sim_ms"] - T0 == 400_000
    assert stall_finding["detected_sim_ms"] - T0 == 520_000
    assert stall_finding["compared_values"] == {
        "retained_bytes": 500_000_000,
        "retained_progress_pct": "50.000",
        "displayed_progress_pct": "50.000",
        "unchanged_elapsed_ms": 200_000,
        "throughput_mbps": "0.000",
        "connected": True,
        "stage": "DOWNLOADING",
        # The sixteen named reports are a selection of these: baseline at 395 s until now.
        "reports_in_window": 42,
        "first_report_sim_ms": T0 + 395_000,
        "last_report_sim_ms": sim_ms,
    }
    stall_report = _last_report(recording, stall_index, 600)
    assert stall_report["source_sim_ms"] == sim_ms
    assert stall_report["retained_bytes"] == 500_000_000
    assert stall_report["displayed_progress_pct"] == "50.000"
    # The snapshot's own decimal serialization is "0"; the finding's compared value is "0.000".
    assert stall_report["throughput_mbps"] == "0"
    assert sim_ms - stall_report["source_sim_ms"] == 0

    # Display behind the download: 50 % displayed, 750 MB, 75 %, 10 Mbps; mismatch since 485 s,
    # detected 515 s.
    assert stale["summary"] == "ABNORMAL_OBSERVATION"
    stale_finding = stale["findings"][0]
    assert stale_finding["status"] == "OPEN"
    assert stale_finding["first_seen_sim_ms"] - T0 == 485_000
    assert stale_finding["detected_sim_ms"] - T0 == 515_000
    assert stale_finding["compared_values"] == {
        "retained_progress_pct": "75.000",
        "displayed_progress_pct": "50.000",
        "gap_pp": "25.000",
        "throughput_mbps": "10.000",
        "continuing_progress": True,
        "sim_ms": sim_ms,
        "reports_in_window": 25,
        "first_report_sim_ms": T0 + 480_000,
        "last_report_sim_ms": sim_ms,
    }
    stale_report = _last_report(recording, stale_index, 600)
    assert stale_report["source_sim_ms"] == sim_ms
    assert stale_report["retained_bytes"] == 750_000_000
    assert stale_report["displayed_progress_pct"] == "50.000"
    assert stale_report["throughput_mbps"] == "10.000"
    assert sim_ms - stale_report["source_sim_ms"] == 0

    # No current reports: last known 50 % and 500 MB at 400 s, age 200 s, everything current
    # unknown; detected 415 s.
    assert missing["summary"] == "INSUFFICIENT_EVIDENCE"
    assert missing["summary_evidence_grade"] == "INSUFFICIENT"
    assert missing["fresh_valid_samples"] == 0
    missing_finding = missing["findings"][0]
    assert missing_finding["status"] == "OPEN"
    assert missing_finding["first_seen_sim_ms"] - T0 == 415_000
    assert missing_finding["detected_sim_ms"] - T0 == 415_000
    assert missing_finding["compared_values"] == {
        "age_ms": 200_000,
        "stale_after_ms": 15_000,
        "expected_heartbeat_ms": 5_000,
        "last_report_sim_ms": T0 + 400_000,
        "last_reported_stage": "DOWNLOADING",
    }
    missing_report = _last_report(recording, missing_index, 600)
    assert missing_report["source_sim_ms"] == T0 + 400_000
    assert missing_report["retained_bytes"] == 500_000_000
    assert missing_report["displayed_progress_pct"] == "50.000"
    assert missing_report["throughput_mbps"] == "10.000"
    assert sim_ms - missing_report["source_sim_ms"] == 200_000


def test_end_shows_failure_completion_and_unconfirmed_from_delivered_reports(
    recording: dict[str, dict],
) -> None:
    end = recording["part-2.json"]["end"]
    assert end["t"] == END_T
    assert end["sim_ms"] == T0 + END_T * 1000
    outcomes = end["observed_outcome"]
    assert set(outcomes.values()) == {"COMPLETED", "FAILED", "UNCONFIRMED"}

    reports = _reports(recording)
    codes = _codes(recording)
    derived: dict[str, str] = {}
    for code in codes:
        rows = [report for report in reports if report["synthetic_code"] == code]
        terminal = [report for report in rows if report["terminal_report"]]
        assert len(terminal) <= 1
        if terminal:
            derived[code] = {
                "COMPLETED": "COMPLETED",
                "FAILED": "FAILED",
                "CANCELLED": "CANCELLED",
            }[terminal[0]["reported_stage"]]
        else:
            derived[code] = "UNCONFIRMED"
    assert derived == outcomes

    failed_code = next(code for code, outcome in outcomes.items() if outcome == "FAILED")
    completed_code = next(code for code, outcome in outcomes.items() if outcome == "COMPLETED")
    unconfirmed_code = next(code for code, outcome in outcomes.items() if outcome == "UNCONFIRMED")
    assert len({failed_code, completed_code, unconfirmed_code}) == 3

    failed_index = codes.index(failed_code)
    completed_index = codes.index(completed_code)
    unconfirmed_index = codes.index(unconfirmed_code)

    # Failed at 700 s with TRANSFER_TIMEOUT.
    failed_rows = [report for report in reports if report["synthetic_code"] == failed_code]
    failed_terminal = failed_rows[-1]
    assert failed_terminal["terminal_report"] is True
    assert failed_terminal["source_sim_ms"] == T0 + 700_000
    assert failed_terminal["delivered_sim_ms"] == T0 + 700_000
    assert failed_terminal["reported_stage"] == "FAILED"
    assert failed_terminal["failure_code"] == "TRANSFER_TIMEOUT"
    assert failed_terminal["reported_version"] == "SYN-1.4.0"
    assert all(report["terminal_report"] is False for report in failed_rows[:-1])
    assert _last_report(recording, failed_index, 695)["reported_stage"] == "DOWNLOADING"
    assert _last_report(recording, failed_index, 700)["terminal_report"] is True
    failed_end = _decode_result(recording, END_T, failed_index)
    assert failed_end["summary"] == "CONFIRMED_FAILURE"
    assert [finding["status"] for finding in failed_end["findings"]] == ["ENDED_UNRESOLVED"]
    failed_finding = failed_end["findings"][0]
    assert failed_finding["resolution"] == "ENDED_UNRESOLVED"
    assert failed_finding["resolved_sim_ms"] == T0 + 700_000
    assert failed_finding["compared_values"] == {
        "terminal_stage": "FAILED",
        "failure_code": "TRANSFER_TIMEOUT",
    }

    # Completed at 1,055 s with version SYN-1.5.0.
    completed_rows = [report for report in reports if report["synthetic_code"] == completed_code]
    completed_terminal = completed_rows[-1]
    assert completed_terminal["terminal_report"] is True
    assert completed_terminal["source_sim_ms"] == T0 + 1_055_000
    assert completed_terminal["reported_stage"] == "COMPLETED"
    assert completed_terminal["reported_version"] == "SYN-1.5.0"
    assert completed_terminal["failure_code"] is None
    completed_end = _decode_result(recording, END_T, completed_index)
    assert completed_end["summary"] == "NORMAL_OPERATION"
    assert [finding["status"] for finding in completed_end["findings"]] == ["RESOLVED"]
    assert completed_end["findings"][0]["resolution"] == "RECOVERED"
    assert completed_end["findings"][0]["resolved_sim_ms"] == T0 + 695_000

    # Unconfirmed: no terminal report was ever delivered; the last report is 655 s old at the end.
    unconfirmed_rows = [
        report for report in reports if report["synthetic_code"] == unconfirmed_code
    ]
    assert all(report["terminal_report"] is False for report in unconfirmed_rows)
    unconfirmed_last = unconfirmed_rows[-1]
    assert unconfirmed_last["source_sim_ms"] == T0 + 400_000
    assert unconfirmed_last["reported_stage"] == "DOWNLOADING"
    assert end["sim_ms"] - unconfirmed_last["source_sim_ms"] == 655_000
    unconfirmed_end = _decode_result(recording, END_T, unconfirmed_index)
    assert unconfirmed_end["summary"] == "INSUFFICIENT_EVIDENCE"
    assert [finding["status"] for finding in unconfirmed_end["findings"]] == ["OPEN"]
    assert unconfirmed_end["findings"][0]["code"] == "TELEMETRY_STALE"


# ---------------------------------------------------------- events, history and neutral order


def test_diagnostic_events_and_evidence_history_form_one_consistent_timeline(
    recording: dict[str, dict],
) -> None:
    events = _events(recording)
    catalog = _catalog(recording)
    codes = _codes(recording)
    by_id = {finding["occurrence_id"]: finding for finding in catalog}
    assert len(by_id) == len(catalog) == 3
    for occurrence_id in by_id:
        assert re.fullmatch(r"occ_[0-9a-f]{20}", occurrence_id)
    assert [event["sim_ms"] for event in events] == sorted(event["sim_ms"] for event in events)

    per_vehicle: dict[str, list[dict]] = {}
    for event in events:
        code = by_id[event["occurrence_id"]]["synthetic_code"]
        per_vehicle.setdefault(code, []).append(event)
        assert event["code"] == by_id[event["occurrence_id"]]["code"]
    assert set(per_vehicle) == set(codes)
    for vehicle_events in per_vehicle.values():
        assert [event["event_index"] for event in vehicle_events] == list(
            range(len(vehicle_events))
        )

    opened = sorted(
        by_id[event["occurrence_id"]]["code"]
        for event in events
        if event["event_type"] == "FINDING_OPENED"
    )
    assert opened == sorted(finding["code"] for finding in catalog)

    # Every event happens on a recorded five-second step, and its status_after is that step's
    # finding status; the event evidence is the newest evidence-history entry at that step.
    for event in events:
        offset = event["sim_ms"] - T0
        assert offset % STEP == 0
        t = offset // 1000
        code = by_id[event["occurrence_id"]]["synthetic_code"]
        result = _decode_result(recording, t, codes.index(code))
        finding = next(
            entry
            for entry in result["findings"]
            if entry["occurrence_id"] == event["occurrence_id"]
        )
        assert finding["status"] == event["status_after"]
        decoded_event = _decode_event(event, _texts(recording))
        assert finding["evidence_history"][-1] == decoded_event["evidence"]

    at_end = [
        finding
        for index in range(3)
        for finding in _decode_result(recording, END_T, index)["findings"]
    ]
    histories = {finding["code"]: finding["evidence_history"] for finding in at_end}
    assert {code: [entry["phase"] for entry in entries] for code, entries in histories.items()} == {
        "DOWNLOAD_STALLED": ["FINDING_OPENED", "FINDING_ENDED_UNRESOLVED"],
        "PROGRESS_REPORTING_MISMATCH": ["FINDING_OPENED", "FINDING_RECOVERED"],
        "TELEMETRY_STALE": ["FINDING_OPENED"],
    }


def test_vehicle_order_and_codes_follow_content_not_the_case_list(
    recording: dict[str, dict], engine_runs: dict[str, object]
) -> None:
    mapping = _match_case_vehicle(recording, engine_runs, 600)
    assert sorted(mapping.values()) == [0, 1, 2]
    # The supplied case list is (actual_stall, stale_display, missing_telemetry); the recorded
    # vehicle order is content-derived and is not that list.
    assert [mapping[case] for case in CASES] != [0, 1, 2]
    assert _codes(recording) == [f"SYN-VEH-{101 + index:03d}" for index in range(3)]
    # Each case's whole timeline stays with the same synthetic vehicle code.
    for case in CASES:
        index = mapping[case]
        expected_end = evaluate(
            engine_runs[case].observations, load_default_policy(), T0 + END_T * 1000
        ).model_dump(mode="json")
        assert _decode_result(recording, END_T, index) == expected_end
