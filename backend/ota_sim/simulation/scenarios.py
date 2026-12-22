"""Deterministic core fixtures. Names stay on the private simulator side."""

from __future__ import annotations

from types import MappingProxyType

from ota_sim.simulation.config import (
    DisplayFreeze,
    Faults,
    SimulationConfig,
    TelemetrySuppression,
    TransferFreeze,
)

CORE_CASES: tuple[str, ...] = (
    "healthy",
    "actual_stall",
    "stale_display",
    "missing_telemetry",
)
RECOVERY_CASE = "missing_telemetry_recovery"
ALL_CORE_CASE_VARIANTS = (*CORE_CASES, RECOVERY_CASE)

_CASE_LABELS = MappingProxyType(
    {
        "healthy": "01 Healthy",
        "actual_stall": "04 A Actual transfer stall",
        "stale_display": "05 B Stale progress display",
        "missing_telemetry": "12 C Missing telemetry",
        "missing_telemetry_recovery": "12 C Missing telemetry recovery variant",
    }
)


def _base_config() -> SimulationConfig:
    return SimulationConfig(
        seed=42, vehicle_id="SYN-VEH-001", vehicle_profile="synthetic-sedan-lr-v1"
    )


def core_config(case: str) -> SimulationConfig:
    """Return an isolated configuration for one of the hand-written core cases."""

    if case not in ALL_CORE_CASE_VARIANTS:
        raise ValueError(f"unknown core case: {case}")
    config = _base_config()
    if case == "healthy":
        return config
    if case == "actual_stall":
        return config.model_copy(
            update={
                "faults": Faults(
                    transfer_freeze=TransferFreeze(at_download_ms=400_000, timeout_ms=300_000)
                )
            }
        )
    if case == "stale_display":
        return config.model_copy(
            update={
                "faults": Faults(
                    display_freeze=DisplayFreeze(
                        at_download_ms=400_000,
                        until_download_ms=680_000,
                        frozen_pct=50,
                    )
                )
            }
        )
    if case == "missing_telemetry":
        return config.model_copy(
            update={
                "faults": Faults(
                    telemetry_suppression=TelemetrySuppression(after_download_ms=400_000)
                )
            }
        )
    return config.model_copy(
        update={
            "faults": Faults(
                telemetry_suppression=TelemetrySuppression(
                    after_download_ms=400_000,
                    resume_at_download_ms=650_000,
                )
            )
        }
    )


def core_case_label(case: str) -> str:
    return _CASE_LABELS[case]
