"""Random runs for the evidence tests: simulated sessions and hand-made report streams."""

from __future__ import annotations

import hashlib
import json
import random
from decimal import Decimal
from typing import Any

from ota_sim.observation.contracts import ObservedSnapshot, OtaStage
from ota_sim.simulation.config import (
    CheckpointLoss,
    DisplayFreeze,
    Faults,
    NetworkOutage,
    SimulationConfig,
    TelemetrySuppression,
    TransferFreeze,
)

from .helpers import snap


def random_config(seed: int) -> SimulationConfig:
    """A session with any mixture of the faults that the simulator knows."""

    rng = random.Random(f"evidence-config-{seed}")
    mbps = rng.choice(["0", "0.5", "1", "1.5", "1.9", "2", "2.5", "3", "5", "10", "10", "40"])
    seconds = rng.randint(200, 1200)
    package = max(1_000_000, int(Decimal(mbps) * 125_000 * seconds)) + rng.randint(0, 999)
    faults: dict[str, Any] = {}
    if rng.random() < 0.3:
        faults["transfer_freeze"] = TransferFreeze(
            at_download_ms=rng.randint(0, seconds) * 1000,
            timeout_ms=rng.randint(130, 600) * 1000,
        )
    if rng.random() < 0.4:
        begin = rng.randint(0, seconds)
        faults["display_freeze"] = DisplayFreeze(
            at_download_ms=begin * 1000,
            until_download_ms=(begin + rng.randint(20, 700)) * 1000,
            frozen_pct=rng.randint(0, 100),
        )
    if rng.random() < 0.35:
        begin = rng.randint(0, seconds)
        resume = None if rng.random() < 0.2 else (begin + rng.randint(3, 400)) * 1000
        faults["telemetry_suppression"] = TelemetrySuppression(
            after_download_ms=begin * 1000, resume_at_download_ms=resume
        )
    if rng.random() < 0.5:
        at, outages = rng.randint(0, 100), []
        for _ in range(rng.randint(1, 16)):
            length = rng.choice([1, 2, 5, 12, 40, 150])
            outages.append(NetworkOutage(at_download_ms=at * 1000, duration_ms=length * 1000))
            at += length + rng.randint(3, 90)
        faults["network_outages"] = tuple(outages)
    if rng.random() < 0.3:
        losses = {}
        for _ in range(rng.randint(1, 9)):
            trigger = rng.randint(1, package - 1)
            losses[trigger] = CheckpointLoss(
                at_retained_bytes=trigger,
                rollback_bytes=rng.randint(0, trigger),
                wait_ms=rng.randint(0, 30) * 1000,
            )
        faults["checkpoint_losses"] = tuple(losses.values())
    faults["verification_failure"] = rng.random() < 0.1
    return SimulationConfig(
        seed=seed,
        package_size_bytes=package,
        bandwidth_mbps=Decimal(mbps),
        watchdog_ms=3_000_000,
        faults=Faults(**faults),
    )


def random_stream(seed: int) -> list[ObservedSnapshot]:
    """Reports that no simulator sends: late, repeated, lost, extra, with falling counters."""

    rng = random.Random(f"evidence-stream-{seed}")
    package = rng.choice([300_000_000, 1_000_000_000])
    rows: list[ObservedSnapshot] = []
    number, second, received, shown, retries = 1, rng.randint(0, 20), 0, Decimal(0), 0
    stage, connected = OtaStage.DOWNLOADING, True
    end = second + rng.randint(300, 2400)
    rate, screen, burst = 10.0, "right", 0.0
    lost_until, change = 0, 0
    while second < end and received < package:
        if second >= change:
            # A new situation for a while.
            change = second + rng.choice([20, 45, 90, 150, 300, 700])
            rate = rng.choice([0, 0, 0.4, 1, 1.9, 2.5, 3, 10, 10, 30])
            screen = rng.choice(["right", "right", "frozen", "frozen", "near"])
            burst = rng.choice([0, 0, 0, 0.1, 0.5])
            connected = rng.random() > 0.06
            stage = OtaStage.DOWNLOADING if rng.random() > 0.08 else OtaStage.TRANSFER_PAUSED
            if rng.random() < 0.15:
                lost_until = second + rng.choice([6, 11, 16, 40, 200])
            if rng.random() < 0.05:
                received = int(received * rng.random())
            if rng.random() < 0.06:
                retries = rng.randint(0, retries)
        step = rng.choice([1, 2, 3]) if rng.random() < 0.08 else 5
        heartbeat = second % 5 == 0
        if not heartbeat:
            step = 5 - second % 5
        if rng.random() < burst:
            retries += rng.choice([1, 1, 2, 7])
        share = Decimal(received) * 100 / package
        if screen == "right":
            shown = share
        elif screen == "near":
            shown = max(Decimal(0), share - Decimal(rng.choice([1, 2, 3, 9, 10, 11])))
        if second >= lost_until and rng.random() > 0.01:
            late = rng.choice([0, 400, 1000, 2500, 6000]) if rng.random() < 0.05 else 0
            rows.append(
                snap(
                    number,
                    second * 1000,
                    delivered_sim_ms=second * 1000 + late,
                    stage=stage,
                    retained=received,
                    package=package,
                    displayed=min(Decimal(100), shown),
                    throughput=str(rate),
                    connected=connected,
                    retries=retries,
                    heartbeat=heartbeat,
                )
            )
            if rng.random() < 0.02:
                rows.append(rows[-1].model_copy(update={"delivered_sim_ms": second * 1000 + 7000}))
        number += 1
        if connected and stage is OtaStage.DOWNLOADING:
            received = min(package, received + int(rate * 125_000 * step))
        second += step
    if rng.random() < 0.5:
        final = rng.choice([OtaStage.COMPLETED, OtaStage.FAILED, OtaStage.CANCELLED])
        rows.append(snap(number, second * 1000, stage=final, retained=received, package=package))
    return rows


def conclusions(result: Any) -> dict[str, Any]:
    """A result without the choice of its evidence: everything that must never change."""

    plain = result.model_dump(mode="json")
    entries = [*plain["findings"], *(e["evidence"] for e in plain["events"])]
    entries += [entry for f in plain["findings"] for entry in f["evidence_history"]]
    for entry in entries:
        del entry["sample_refs"]
        values = entry["compared_values"]
        if values.pop("reports_in_window", None) is not None:
            del values["first_report_sim_ms"]
            # The end of a silence named its last report before as well.
            if "fresh_reports" not in values:
                del values["last_report_sim_ms"]
    return plain


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
