"""Generate real-engine fixtures for the page outcome cases.

Run from the repository root:

    uv run --frozen python frontend/tests/fixtures/generate_engine_cases.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.engine import DiagnosticEngine
from ota_sim.diagnostics.policy import load_default_policy
from ota_sim.simulation.config import (
    DisplayFreeze,
    Faults,
    NetworkOutage,
    SimulationConfig,
    TelemetrySuppression,
    TransferFreeze,
)
from ota_sim.simulation.scenarios import core_config

OUT = Path(__file__).with_name("engine_cases.json")
CODE = "ENGINE-FIXTURE"

# Each situation is produced by the real simulation + diagnostic engine. No field is
# typed by hand; this script only selects a position and serializes the public
# VehicleAtPosition vocabulary used by the page.
CASES: list[dict[str, Any]] = [
    {
        "name": "a_transfer_freeze_with_missing_reports_at_600",
        "t": 600,
        "faults": Faults(
            transfer_freeze=TransferFreeze(at_download_ms=400_000, timeout_ms=600_000),
            telemetry_suppression=TelemetrySuppression(after_download_ms=560_000),
        ),
        "at_end": False,
    },
    {
        "name": "a_display_freeze_with_missing_reports_at_600",
        "t": 600,
        "faults": Faults(
            display_freeze=DisplayFreeze(
                at_download_ms=400_000, until_download_ms=680_000, frozen_pct=50
            ),
            telemetry_suppression=TelemetrySuppression(after_download_ms=560_000),
        ),
        "at_end": False,
    },
    {
        "name": "b_network_outage_at_450",
        "t": 450,
        "faults": Faults(network_outages=(NetworkOutage(at_download_ms=400_000, duration_ms=120_000),)),
        "at_end": False,
    },
    {
        "name": "b_after_download_at_870",
        "t": 870,
        "faults": Faults(),
        "at_end": False,
    },
    {
        "name": "c_completed_without_any_finding",
        "t": 1055,
        "faults": Faults(),
        "at_end": True,
    },
    {
        "name": "c_completed_with_open_finding",
        "t": 1055,
        "faults": Faults(
            display_freeze=DisplayFreeze(
                at_download_ms=400_000, until_download_ms=1_200_000, frozen_pct=50
            )
        ),
        "at_end": True,
    },
]


def _report(observation: Any) -> dict[str, Any]:
    return {
        "synthetic_code": CODE,
        "source_sequence": observation.source_sequence,
        "source_sim_ms": observation.source_sim_ms,
        "delivered_sim_ms": observation.delivered_sim_ms,
        "heartbeat": observation.heartbeat,
        "terminal_report": observation.terminal_report,
        "reported_stage": observation.reported_stage.value,
        "retained_bytes": observation.retained_bytes,
        "package_size_bytes": observation.package_size_bytes,
        "displayed_progress_pct": str(observation.displayed_progress_pct),
        "throughput_mbps": str(observation.throughput_mbps),
        "connected": observation.connected,
        "retries": observation.retries,
        "latency_ms": observation.latency_ms,
        "storage_available_bytes": observation.storage_available_bytes,
        "reported_version": observation.reported_version,
        "target_version": observation.target_version,
        "failure_code": observation.failure_code.value if observation.failure_code else None,
    }


def _evidence(event: Any) -> dict[str, Any]:
    evidence = event.evidence
    return {
        "phase": evidence.phase.value,
        "sim_ms": evidence.sim_ms,
        "sample_refs": list(evidence.sample_refs),
        "compared_values": dict(evidence.compared_values),
        "threshold": evidence.threshold,
        "reason": evidence.reason,
    }


def _vehicle(config: SimulationConfig, faults: Faults, t: int, at_end: bool) -> dict[str, Any]:
    run = HeadlessRunner(config.model_copy(update={"faults": faults})).run()
    t0 = next(
        observation.delivered_sim_ms
        for observation in run.observations
        if observation.reported_stage.value == "DOWNLOADING"
    )
    sim_ms = t0 + t * 1000
    observations = [o for o in run.observations if o.delivered_sim_ms <= sim_ms]
    diagnostics = DiagnosticEngine(load_default_policy()).evaluate(observations, sim_ms)
    reports = [_report(o) for o in observations if o.source_sim_ms >= t0]
    latest = reports[-1] if reports else None
    events = [event for event in diagnostics.events if event.sim_ms <= sim_ms]
    findings = []
    for finding in diagnostics.findings:
        history = [
            _evidence(event)
            for event in events
            if event.occurrence_id == finding.occurrence_id
        ]
        findings.append(
            {
                "occurrence_id": finding.occurrence_id,
                "code": finding.code,
                "scope": finding.scope,
                "classification": finding.classification.value,
                "severity": finding.severity.value,
                "evidence_grade": finding.evidence_grade.value,
                "status": finding.status.value,
                "status_reason": finding.status_reason,
                "first_seen_sim_ms": finding.first_seen_sim_ms,
                "detected_sim_ms": finding.detected_sim_ms,
                "last_seen_sim_ms": finding.last_seen_sim_ms,
                "resolved_sim_ms": finding.resolved_sim_ms,
                "resolution": finding.resolution.value if finding.resolution else None,
                "sample_refs": list(finding.sample_refs),
                "compared_values": dict(finding.compared_values),
                "threshold": finding.threshold,
                "suggested_next_check": finding.suggested_next_check,
                "uncertainty": finding.uncertainty,
                "evidence_history": history,
            }
        )
    result = {
        "sim_ms": sim_ms,
        "summary": diagnostics.summary.value,
        "summary_detail": diagnostics.summary_detail,
        "summary_evidence_grade": diagnostics.summary_evidence_grade.value,
        "fresh_valid_samples": diagnostics.fresh_valid_samples,
        "findings": findings,
        "assessment": diagnostics.assessment.value,
        "checks": [
            {
                "code": check.code,
                "result": check.result,
                "reason_code": check.reason_code,
                "reason": check.reason,
                "window_start_sim_ms": check.window_start_sim_ms,
                "required_ms": check.required_ms,
                "occurrence_id": check.occurrence_id,
            }
            for check in diagnostics.checks
        ],
        "suspended": list(diagnostics.suspended),
    }
    outcome = run.observed_outcome if at_end else None
    return {
        "vehicle": {
            "synthetic_code": CODE,
            "profile": config.vehicle_profile,
            "starting_version": config.initial_version,
            "target_version": config.target_version,
            "package_size_bytes": config.package_size_bytes,
        },
        "reports": reports,
        "latest_report": latest,
        "result": result,
        "findings": findings,
        "observed_outcome": outcome if outcome in {"COMPLETED", "FAILED", "CANCELLED", "UNCONFIRMED"} else None,
    }


def main() -> None:
    config = core_config("healthy")
    cases = []
    for case in CASES:
        vehicle = _vehicle(config, case["faults"], case["t"], case["at_end"])
        cases.append(
            {
                "name": case["name"],
                "positionMs": case["t"] * 1000,
                "timeOriginSimMs": 40_000,
                "vehicle": vehicle,
            }
        )
    OUT.write_text(json.dumps({"generated_by": "generate_engine_cases.py", "cases": cases}, indent=2) + "\n")


if __name__ == "__main__":
    main()
