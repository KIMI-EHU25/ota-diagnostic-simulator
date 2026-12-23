"""Explainable but storage-neutral diagnostic result types."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, NoReturn, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

type JsonScalar = str | int | bool | None


class FindingClassification(StrEnum):
    OBSERVED_SYMPTOM = "OBSERVED_SYMPTOM"
    POSSIBLE_CONTRIBUTOR = "POSSIBLE_CONTRIBUTOR"
    OBSERVABILITY_GAP = "OBSERVABILITY_GAP"


class Severity(StrEnum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    INFO = "INFO"


class EvidenceGrade(StrEnum):
    STRONG = "STRONG"
    MODERATE = "MODERATE"
    LIMITED = "LIMITED"
    INSUFFICIENT = "INSUFFICIENT"


class FindingStatus(StrEnum):
    OPEN = "OPEN"
    SUSPENDED = "SUSPENDED"
    RESOLVED = "RESOLVED"
    ENDED_UNRESOLVED = "ENDED_UNRESOLVED"


class Resolution(StrEnum):
    RECOVERED = "RECOVERED"
    ENDED_UNRESOLVED = "ENDED_UNRESOLVED"


class DiagnosticEventType(StrEnum):
    FINDING_OPENED = "FINDING_OPENED"
    FINDING_SUSPENDED = "FINDING_SUSPENDED"
    FINDING_RESUMED = "FINDING_RESUMED"
    FINDING_RECOVERED = "FINDING_RECOVERED"
    FINDING_ENDED_UNRESOLVED = "FINDING_ENDED_UNRESOLVED"


class SummaryCode(StrEnum):
    """Session-level summaries; these are never stored as findings."""

    CONFIRMED_FAILURE = "CONFIRMED_FAILURE"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    ABNORMAL_OBSERVATION = "ABNORMAL_OBSERVATION"
    NORMAL_OPERATION = "NORMAL_OPERATION"


class FrozenValues(dict[str, JsonScalar]):
    """Read-only snapshot of the values compared for a finding or its evidence.

    It stays a ``dict`` subclass so equality and JSON stay those of a plain
    mapping, but every mutating operation is refused. Compared values are
    scalars, so a shallow copy made at validation time is a complete snapshot
    independent of the dict handed to the model.
    """

    __slots__ = ("_sealed",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if getattr(self, "_sealed", False):
            raise TypeError(f"{type(self).__name__} is read-only")
        super().__init__(*args, **kwargs)
        object.__setattr__(self, "_sealed", True)

    def _refuse(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError(f"{type(self).__name__} is read-only")

    __setitem__ = _refuse
    __delitem__ = _refuse
    clear = _refuse
    pop = _refuse
    popitem = _refuse
    setdefault = _refuse
    update = _refuse
    __ior__ = _refuse

    def __setattr__(self, name: str, value: Any) -> NoReturn:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def __copy__(self) -> Self:
        return type(self)(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        copied = type(self)(self)
        memo[id(self)] = copied
        return copied

    def __reduce__(self) -> tuple[type[Self], tuple[dict[str, JsonScalar]]]:
        return type(self), (dict(self),)


def _freeze_values(values: Mapping[str, JsonScalar]) -> FrozenValues:
    return values if type(values) is FrozenValues else FrozenValues(values)


class FindingEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    phase: DiagnosticEventType
    sim_ms: int = Field(ge=0)
    sample_refs: tuple[int, ...] = ()
    compared_values: dict[str, JsonScalar] = Field(default_factory=dict, validate_default=True)
    threshold: str
    reason: str | None = None

    @field_validator("compared_values", mode="after")
    @classmethod
    def freeze_compared_values(cls, values: dict[str, JsonScalar]) -> FrozenValues:
        return _freeze_values(values)

    @field_serializer("compared_values")
    def serialize_compared_values(self, values: Mapping[str, JsonScalar]) -> dict[str, JsonScalar]:
        return dict(values)

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        copied = super().model_copy(update=update, deep=deep)
        copied.__dict__["compared_values"] = _freeze_values(copied.compared_values)
        return copied


def _freeze_evidence(item: FindingEvidence | Mapping[str, Any]) -> FindingEvidence:
    """Return evidence whose compared values are read-only.

    ``model_copy`` skips validation, so evidence supplied through an update, or
    built without validation, can still carry a writable mapping.
    """

    if not isinstance(item, FindingEvidence):
        return FindingEvidence.model_validate(item)
    if type(item.compared_values) is FrozenValues:
        return item
    return item.model_copy()


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    occurrence_id: str
    code: str
    scope: str
    classification: FindingClassification
    severity: Severity
    evidence_grade: EvidenceGrade
    status: FindingStatus
    status_reason: str | None = None
    first_seen_sim_ms: int = Field(ge=0)
    detected_sim_ms: int = Field(ge=0)
    last_seen_sim_ms: int = Field(ge=0)
    resolved_sim_ms: int | None = Field(default=None, ge=0)
    resolution: Resolution | None = None
    sample_refs: tuple[int, ...]
    compared_values: dict[str, JsonScalar]
    threshold: str
    suggested_next_check: str
    uncertainty: str
    policy_version: str
    policy_hash: str
    evidence_history: tuple[FindingEvidence, ...]

    @field_validator("compared_values", mode="after")
    @classmethod
    def freeze_compared_values(cls, values: dict[str, JsonScalar]) -> FrozenValues:
        return _freeze_values(values)

    @field_serializer("compared_values")
    def serialize_compared_values(self, values: Mapping[str, JsonScalar]) -> dict[str, JsonScalar]:
        return dict(values)

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        copied = super().model_copy(update=update, deep=deep)
        copied.__dict__["compared_values"] = _freeze_values(copied.compared_values)
        copied.__dict__["evidence_history"] = tuple(
            _freeze_evidence(item) for item in copied.evidence_history
        )
        return copied

    @model_validator(mode="after")
    def validate_resolution(self) -> Self:
        if self.status in {FindingStatus.RESOLVED, FindingStatus.ENDED_UNRESOLVED}:
            if self.resolved_sim_ms is None or self.resolution is None:
                raise ValueError("terminal findings need resolved_sim_ms and resolution")
        elif self.resolved_sim_ms is not None or self.resolution is not None:
            raise ValueError("active findings cannot carry a resolution")
        if self.status is FindingStatus.RESOLVED and self.resolution is not Resolution.RECOVERED:
            raise ValueError("RESOLVED requires RECOVERED")
        if (
            self.status is FindingStatus.ENDED_UNRESOLVED
            and self.resolution is not Resolution.ENDED_UNRESOLVED
        ):
            raise ValueError("ENDED_UNRESOLVED requires the matching resolution")
        if self.detected_sim_ms < self.first_seen_sim_ms:
            raise ValueError("detected time cannot precede first_seen")
        if self.last_seen_sim_ms < self.detected_sim_ms:
            raise ValueError("last_seen cannot precede detected")
        if not self.evidence_history:
            raise ValueError("a finding must retain its opening evidence")
        return self


class DiagnosticEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_index: int = Field(ge=0)
    event_type: DiagnosticEventType
    sim_ms: int = Field(ge=0)
    code: str
    occurrence_id: str
    status_after: FindingStatus
    evidence: FindingEvidence


class DiagnosticResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evaluation_sim_ms: int = Field(ge=0)
    policy_version: str
    policy_hash: str
    summary: SummaryCode
    summary_detail: str
    summary_evidence_grade: EvidenceGrade
    fresh_valid_samples: int = Field(ge=0)
    findings: tuple[Finding, ...]
    events: tuple[DiagnosticEvent, ...]

    def finding(self, code: str) -> Finding | None:
        current = [finding for finding in self.findings if finding.code == code]
        return current[-1] if current else None

    @property
    def evidence_grade(self) -> EvidenceGrade:
        """Alias for the session summary's evidence grade."""

        return self.summary_evidence_grade
