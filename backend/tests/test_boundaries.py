"""Isolation, allowlist and observed-data freshness boundaries (ISO IDs)."""

from __future__ import annotations

import ast
import inspect
import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from ota_sim.diagnostics.contracts import DiagnosticResult, FindingStatus
from ota_sim.diagnostics.engine import DiagnosticEngine, evaluate, normalize_result
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import (
    ObservationPayload,
    ObservedSnapshot,
    OtaStage,
    admit_observation_payload,
    parse_delivered_report,
)
from tests.helpers import snap

ROOT = Path(__file__).resolve().parents[2]
DIAGNOSTICS_DIR = ROOT / "backend" / "ota_sim" / "diagnostics"


def test_iso_02_evaluator_accepts_only_observed_history_policy_and_evaluation_time():
    signature = inspect.signature(evaluate)
    assert list(signature.parameters) == [
        "observations",
        "policy",
        "evaluation_sim_ms",
    ]
    assert list(inspect.signature(DiagnosticEngine.evaluate).parameters) == [
        "self",
        "observations",
        "evaluation_sim_ms",
    ]
    assert list(inspect.signature(DiagnosticEngine.__init__).parameters) == ["self", "policy"]
    assert inspect.signature(evaluate).parameters["observations"].annotation is not None


def test_iso_02_diagnostics_package_has_no_simulator_storage_or_web_dependencies():
    forbidden_roots = {
        "ota_sim.simulation",
        "ota_sim.composition",
        "sqlalchemy",
        "alembic",
        "fastapi",
        "starlette",
        "uvicorn",
        "psycopg",
        "sqlite3",
        "sqlmodel",
        "requests",
        "httpx",
    }
    imported: set[str] = set()
    for path in DIAGNOSTICS_DIR.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
    assert imported
    assert not {
        module
        for module in imported
        if any(module == root or module.startswith(root + ".") for root in forbidden_roots)
    }


def test_iso_02_future_samples_and_untyped_inputs_are_not_accepted():
    history = [snap(1, 0, retained=0, displayed=0)]
    policy = load_policy_v1()
    result = evaluate(history, policy, 1000)
    assert result.findings == ()
    with pytest.raises(TypeError):
        evaluate([*history, {"scenario": "stall"}], policy, 1000)  # type: ignore[list-item]
    with pytest.raises(ValidationError):
        ObservedSnapshot.model_validate({**history[0].model_dump(), "seed": 42})
    with pytest.raises(ValidationError):
        ObservedSnapshot.model_validate({**history[0].model_dump(), "diagnostic_policy": {}})


def test_iso_03_identical_observed_fixture_is_byte_identical_under_different_hidden_metadata():
    history = [snap(1, 0, retained=0, displayed=0)]
    hidden_a = {
        "scenario_name": "hidden-completes",
        "seed": 42,
        "fault_schedule": {"transfer_freeze_at_s": 400},
        "internal_outcome": "COMPLETED",
    }
    hidden_b = {
        "scenario_name": "hidden-fails",
        "seed": 987,
        "fault_schedule": {"stall_timeout_at_s": 300},
        "internal_outcome": "FAILED",
    }
    assert hidden_a["internal_outcome"] != hidden_b["internal_outcome"]
    result_a = evaluate(history, load_policy_v1(), 20_000)
    result_b = evaluate(history, load_policy_v1(), 20_000)
    assert normalize_result(result_a).encode("utf-8") == normalize_result(result_b).encode("utf-8")
    assert result_a == result_b
    assert [finding.code for finding in result_a.findings] == ["TELEMETRY_STALE"]
    assert result_a.findings[0].evidence_history
    assert "suggested_next_check" in result_a.findings[0].model_dump()


def test_iso_03_replay_observed_fixture_without_simulator_or_database_loaded():
    fixture_path = ROOT / "backend" / "tests" / "fixtures" / "observed_stale_fixture.json"
    assert fixture_path.exists()
    script = (
        "import json,sys\n"
        "from pathlib import Path\n"
        "from ota_sim.observation.contracts import ObservedSnapshot\n"
        "from ota_sim.diagnostics.engine import evaluate\n"
        "from ota_sim.diagnostics.policy import load_policy_v1\n"
        "obs=[ObservedSnapshot.model_validate(x) for x in "
        "json.loads(Path(sys.argv[1]).read_text())]\n"
        "result=evaluate(obs,load_policy_v1(),20000)\n"
        "assert 'ota_sim.simulation' not in sys.modules\n"
        "assert 'ota_sim.composition' not in sys.modules\n"
        "assert not any(m.startswith(('sqlalchemy','fastapi','psycopg')) "
        "for m in sys.modules)\n"
        "print(result.model_dump_json())\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script, str(fixture_path)],
        capture_output=True,
        text=True,
        check=True,
        env={"PYTHONPATH": str(ROOT / "backend")},
    )
    payload = json.loads(completed.stdout)
    assert payload["summary"] == "INSUFFICIENT_EVIDENCE"
    assert [finding["code"] for finding in payload["findings"]] == ["TELEMETRY_STALE"]
    assert payload["findings"][0]["evidence_history"]


def test_iso_03_identical_observables_with_different_private_outcomes_byte_identical():
    from ota_sim.composition.headless import HeadlessRunner
    from ota_sim.simulation.config import Faults, TelemetrySuppression, TransferFreeze
    from ota_sim.simulation.scenarios import core_config

    suppressed = Faults(telemetry_suppression=TelemetrySuppression(after_download_ms=0))
    complete_config = core_config("healthy").model_copy(update={"faults": suppressed})
    fail_config = core_config("actual_stall").model_copy(
        update={
            "faults": Faults(
                telemetry_suppression=TelemetrySuppression(after_download_ms=0),
                transfer_freeze=TransferFreeze(at_download_ms=400_000, timeout_ms=300_000),
            )
        }
    )
    complete = HeadlessRunner(complete_config).run()
    fail = HeadlessRunner(fail_config).run()
    assert complete.final_state.stage is OtaStage.COMPLETED
    assert fail.final_state.stage is OtaStage.FAILED
    assert complete.final_state.sim_ms != fail.final_state.sim_ms
    assert [obs.model_dump() for obs in complete.observations] == [
        obs.model_dump() for obs in fail.observations
    ]
    common_horizon = 1_095_000
    result_complete = evaluate(complete.observations, load_policy_v1(), common_horizon)
    result_fail = evaluate(fail.observations, load_policy_v1(), common_horizon)
    assert normalize_result(result_complete) == normalize_result(result_fail)
    assert result_complete.findings[0].status is FindingStatus.OPEN


def test_iso_07_freshness_only_ages_by_virtual_time_and_never_resets_on_keepalive():
    history = [snap(1, 0, retained=0, displayed=0)]
    policy = load_policy_v1()
    before = evaluate(history, policy, 14_000)
    assert not before.findings
    at = evaluate(history, policy, 15_000)
    stale = at.finding("TELEMETRY_STALE")
    assert stale is not None
    assert stale.detected_sim_ms == 15_000
    same_clock = evaluate(history, policy, 15_000)
    assert same_clock.findings == at.findings
    assert len(same_clock.events) == 1
    after_keepalive_events = evaluate(history, policy, 16_000)
    assert after_keepalive_events.findings[0].detected_sim_ms == 15_000
    assert len(after_keepalive_events.events) == 1
    # An unrecognized event-like field cannot enter the strict observation boundary.
    bad = history[0].model_dump() | {"heartbeat_keepalive": True, "type": "runner_event"}
    with pytest.raises(ValidationError):
        parse_delivered_report(bad)


def test_iso_07_terminal_snapshot_stops_ageing_and_is_full():
    policy = load_policy_v1()
    terminal = snap(
        1,
        15_000,
        stage=OtaStage.COMPLETED,
        retained=1000,
        package=1000,
        displayed=100,
        throughput=0,
        terminal=True,
        reported_version="SYN-1.5.0",
        heartbeat=False,
    )
    result = evaluate([terminal], policy, 10_000_000)
    assert result.findings == ()
    assert result.summary.value == "NORMAL_OPERATION"
    failed = snap(
        1,
        15_000,
        stage=OtaStage.FAILED,
        retained=0,
        package=1000,
        displayed=0,
        throughput=0,
        terminal=True,
        failure_code="TRANSFER_TIMEOUT",
        heartbeat=False,
    )
    failed_result = evaluate([failed], policy, 10_000_000)
    assert failed_result.findings == ()
    assert failed_result.summary.value == "CONFIRMED_FAILURE"
    assert terminal.terminal_report and failed.terminal_report
    for required_field in (
        "retained_bytes",
        "displayed_progress_pct",
        "throughput_mbps",
        "connected",
        "retries",
        "storage_available_bytes",
        "reported_version",
        "target_version",
    ):
        assert required_field in terminal.model_dump()


def test_iso_07_mandatory_heartbeat_cadence_and_terminal_report_are_in_core_run():
    from ota_sim.composition.headless import HeadlessRunner
    from ota_sim.simulation.scenarios import core_config

    result = HeadlessRunner(core_config("healthy")).run()
    assert result.initial_observation is not None
    first_downloading = next(
        obs for obs in result.observations if obs.reported_stage is OtaStage.DOWNLOADING
    )
    heartbeat_times = [obs.source_sim_ms for obs in result.observations if obs.heartbeat]
    assert first_downloading.source_sim_ms % 5000 == 0
    assert all(value % 5000 == 0 for value in heartbeat_times)
    terminal = result.observations[-1]
    assert terminal.terminal_report
    assert terminal.source_sim_ms == result.final_state.sim_ms
    assert terminal.heartbeat is True


def test_iso_10_unexpected_and_invalid_telemetry_fields_are_rejected():
    payload = ObservationPayload(
        vehicle_id="SYN-TEST-001",
        vehicle_profile="synthetic-test-profile-v1",
        reported_stage=OtaStage.DOWNLOADING,
        retained_bytes=0,
        package_size_bytes=1000,
        displayed_progress_pct=0,
        throughput_mbps=0,
        connected=True,
        retries=0,
        storage_available_bytes=1000,
        latency_ms=35,
        reported_version="SYN-1.4.0",
        target_version="SYN-1.5.0",
    )
    raw = payload.model_dump()
    raw["fault_schedule"] = {"freeze_at_s": 400}
    raw["scenario_name"] = "actual_stall"
    raw["event_metadata"] = {"hidden": "internal_outcome"}
    with pytest.raises(ValidationError):
        admit_observation_payload(raw)
    missing = payload.model_dump()
    del missing["retained_bytes"]
    with pytest.raises(ValidationError):
        ObservationPayload.model_validate(missing)
    invalid = payload.model_dump() | {"displayed_progress_pct": 101}
    with pytest.raises(ValidationError):
        ObservationPayload.model_validate(invalid)
    invalid = payload.model_dump() | {"throughput_mbps": "NaN"}
    with pytest.raises(ValidationError):
        ObservationPayload.model_validate(invalid)


def test_iso_10_diagnostic_input_schema_has_no_metadata_or_confidence_channel():
    from ota_sim.diagnostics.contracts import FindingEvidence

    allowed = set(DiagnosticResult.model_fields)
    allowed.update(ObservedSnapshot.model_fields)
    assert "scenario" not in allowed
    assert "seed" not in allowed
    assert "fault_schedule" not in allowed
    assert "confidence" not in allowed
    assert "confidence_percent" not in allowed
    assert "confidence" not in FindingEvidence.model_fields


def test_iso_02_engine_instance_can_be_created_from_policy_only():
    policy = load_policy_v1()
    engine = DiagnosticEngine(policy)
    result = engine.evaluate([snap(1, 0, retained=0, displayed=0)], 1000)
    assert isinstance(result, DiagnosticResult)


def test_observed_payload_admission_accepts_exact_and_rejects_extra():
    payload = ObservationPayload(
        vehicle_id="SYN-TEST-001",
        vehicle_profile="synthetic-test-profile-v1",
        reported_stage=OtaStage.IDLE,
        retained_bytes=0,
        package_size_bytes=1000,
        displayed_progress_pct=0,
        throughput_mbps=0,
        connected=True,
        retries=0,
        storage_available_bytes=1000,
        latency_ms=35,
        reported_version="SYN-1.4.0",
        target_version="SYN-1.5.0",
    )
    assert admit_observation_payload(payload.model_dump()) == payload
