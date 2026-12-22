"""Hand-written observed fixtures and boundary helpers for tests."""

from __future__ import annotations

from decimal import Decimal

from ota_sim.diagnostics.contracts import DiagnosticResult
from ota_sim.diagnostics.engine import DiagnosticEngine, evaluate
from ota_sim.diagnostics.policy import DiagnosticPolicy, load_policy_v1
from ota_sim.observation.contracts import (
    TERMINAL_STAGES,
    ObservedSnapshot,
    OtaStage,
)

VEHICLE_ID = "SYN-TEST-001"
VEHICLE_PROFILE = "synthetic-test-profile-v1"
INITIAL_VERSION = "SYN-1.4.0"
TARGET_VERSION = "SYN-1.5.0"


def snap(
    sequence: int,
    sim_ms: int,
    *,
    stage: OtaStage = OtaStage.DOWNLOADING,
    retained: int = 0,
    package: int = 1_000_000_000,
    displayed: Decimal | int | str | None = None,
    throughput: Decimal | int | str = "10",
    connected: bool = True,
    retries: int = 0,
    delivered_sim_ms: int | None = None,
    heartbeat: bool = True,
    terminal: bool | None = None,
    failure_code: str | None = None,
    reported_version: str = INITIAL_VERSION,
    target_version: str = TARGET_VERSION,
    storage_available_bytes: int = 64_000_000_000,
    latency_ms: int | None = 35,
    vehicle_id: str = VEHICLE_ID,
    vehicle_profile: str = VEHICLE_PROFILE,
) -> ObservedSnapshot:
    if displayed is None:
        displayed_value = Decimal(retained) * Decimal(100) / Decimal(package)
    else:
        displayed_value = Decimal(displayed)
    if stage is OtaStage.FAILED and failure_code is None:
        failure_code = "TRANSFER_TIMEOUT"
    if terminal is None:
        terminal = stage in TERMINAL_STAGES
    return ObservedSnapshot(
        source_sequence=sequence,
        source_sim_ms=sim_ms,
        delivered_sim_ms=sim_ms if delivered_sim_ms is None else delivered_sim_ms,
        heartbeat=heartbeat,
        terminal_report=terminal,
        vehicle_id=vehicle_id,
        vehicle_profile=vehicle_profile,
        reported_stage=stage,
        retained_bytes=retained,
        package_size_bytes=package,
        displayed_progress_pct=displayed_value,
        throughput_mbps=Decimal(throughput),
        connected=connected,
        retries=retries,
        storage_available_bytes=storage_available_bytes,
        latency_ms=latency_ms,
        reported_version=reported_version,
        target_version=target_version,
        failure_code=failure_code,
    )


def run_diagnostics(
    observations: list[ObservedSnapshot],
    now_ms: int,
    *,
    policy: DiagnosticPolicy | None = None,
) -> DiagnosticResult:
    return evaluate(observations, policy or load_policy_v1(), now_ms)


def step_diagnostics(
    observations: list[ObservedSnapshot],
    times_ms: list[int],
    *,
    policy: DiagnosticPolicy | None = None,
) -> tuple[DiagnosticEngine, DiagnosticResult]:
    engine = DiagnosticEngine(policy or load_policy_v1())
    result: DiagnosticResult | None = None
    for now_ms in times_ms:
        result = engine.evaluate(observations, now_ms)
    assert result is not None
    return engine, result
