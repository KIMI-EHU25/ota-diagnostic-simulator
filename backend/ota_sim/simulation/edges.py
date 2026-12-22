"""Authoritative OTA-state edge table and the no-side-effect transition guard."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ota_sim.observation.contracts import TERMINAL_STAGES, OtaStage


class FailureReason(StrEnum):
    PRECHECK_FAILED = "PRECHECK_FAILED"
    STORAGE_INSUFFICIENT = "STORAGE_INSUFFICIENT"
    TRANSFER_TIMEOUT = "TRANSFER_TIMEOUT"
    RETRY_EXHAUSTED = "RETRY_EXHAUSTED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"
    INSTALLATION_FAILED = "INSTALLATION_FAILED"
    POST_INSTALL_CHECK_FAILED = "POST_INSTALL_CHECK_FAILED"
    SIM_TIMEOUT = "SIM_TIMEOUT"


class TransitionReason(StrEnum):
    NORMAL = "NORMAL"
    NETWORK_INTERRUPTED = "NETWORK_INTERRUPTED"
    CHECKPOINT_LOST = "CHECKPOINT_LOST"
    RETRY_READY = "RETRY_READY"
    EXPLICIT_CANCELLATION = "EXPLICIT_CANCELLATION"


FAILURE_REASONS = frozenset(reason.value for reason in FailureReason)
ACTIVE_STAGES = frozenset(OtaStage) - TERMINAL_STAGES

# Normal progress edges plus the explicitly supported transfer/retry branches.
NORMAL_EDGES: frozenset[tuple[OtaStage, OtaStage]] = frozenset(
    {
        (OtaStage.IDLE, OtaStage.UPDATE_AVAILABLE),
        (OtaStage.UPDATE_AVAILABLE, OtaStage.PRECHECK),
        (OtaStage.PRECHECK, OtaStage.CONNECTING),
        (OtaStage.CONNECTING, OtaStage.DOWNLOADING),
        (OtaStage.DOWNLOADING, OtaStage.TRANSFER_PAUSED),
        (OtaStage.TRANSFER_PAUSED, OtaStage.CONNECTING),
        (OtaStage.DOWNLOADING, OtaStage.RETRY_WAIT),
        (OtaStage.RETRY_WAIT, OtaStage.CONNECTING),
        (OtaStage.DOWNLOADING, OtaStage.VERIFYING),
        (OtaStage.VERIFYING, OtaStage.READY_TO_INSTALL),
        (OtaStage.READY_TO_INSTALL, OtaStage.INSTALLING),
        (OtaStage.INSTALLING, OtaStage.POST_INSTALL_CHECK),
        (OtaStage.POST_INSTALL_CHECK, OtaStage.COMPLETED),
    }
)


def allowed_edges() -> frozenset[tuple[OtaStage, OtaStage]]:
    """Return every state pair the private machine may traverse.

    Any active state can fail with a named failure reason or reach the explicit
    CANCELLED state. Terminal states have no outgoing edges.
    """

    edges = set(NORMAL_EDGES)
    for stage in ACTIVE_STAGES:
        edges.add((stage, OtaStage.FAILED))
        edges.add((stage, OtaStage.CANCELLED))
    return frozenset(edges)


ALLOWED_EDGES = allowed_edges()


class InvalidTransition(ValueError):
    """Raised before any state mutation when an edge or reason is not allowed."""


@dataclass(frozen=True)
class StageTransition:
    from_stage: OtaStage
    to_stage: OtaStage
    sim_ms: int
    reason: str


def validate_transition(from_stage: OtaStage, to_stage: OtaStage, reason: str) -> None:
    if (from_stage, to_stage) not in ALLOWED_EDGES:
        raise InvalidTransition(f"{from_stage.value} -> {to_stage.value} is not an allowed edge")
    if from_stage in TERMINAL_STAGES:
        raise InvalidTransition("terminal states have no outgoing transitions")
    if to_stage is OtaStage.FAILED:
        if reason not in FAILURE_REASONS:
            raise InvalidTransition("a FAILED transition must carry a known failure reason")
        return
    if to_stage is OtaStage.CANCELLED:
        if reason != TransitionReason.EXPLICIT_CANCELLATION.value:
            raise InvalidTransition("CANCELLED requires the explicit cancellation reason")
        return
    if (
        to_stage is OtaStage.TRANSFER_PAUSED
        and reason != TransitionReason.NETWORK_INTERRUPTED.value
    ):
        raise InvalidTransition("TRANSFER_PAUSED is reserved for a vehicle network interruption")
    if to_stage is OtaStage.RETRY_WAIT and reason != TransitionReason.CHECKPOINT_LOST.value:
        raise InvalidTransition("RETRY_WAIT requires an explicit checkpoint-loss retry")
    if (
        to_stage is OtaStage.CONNECTING
        and from_stage is OtaStage.RETRY_WAIT
        and reason != TransitionReason.RETRY_READY.value
    ):
        raise InvalidTransition("RETRY_WAIT -> CONNECTING requires RETRY_READY")
    if (
        to_stage is OtaStage.CONNECTING
        and from_stage is OtaStage.TRANSFER_PAUSED
        and reason != TransitionReason.NETWORK_INTERRUPTED.value
    ):
        raise InvalidTransition("TRANSFER_PAUSED -> CONNECTING must follow a network interruption")


@dataclass
class OtaStateMachine:
    """Small guard around a stage value. Invalid attempts do not change the stage."""

    stage: OtaStage = OtaStage.IDLE
    transitions: list[StageTransition] | None = None

    def apply(self, to_stage: OtaStage, *, sim_ms: int, reason: str) -> StageTransition:
        validate_transition(self.stage, to_stage, reason)
        record = StageTransition(self.stage, to_stage, sim_ms, reason)
        self.stage = to_stage
        if self.transitions is not None:
            self.transitions.append(record)
        return record
