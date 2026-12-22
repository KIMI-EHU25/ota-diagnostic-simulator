"""Explainable but storage-neutral diagnostic result types."""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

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


class FindingEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    phase: DiagnosticEventType
    sim_ms: int = Field(ge=0)
    sample_refs: tuple[int, ...] = ()
    compared_values: dict[str, JsonScalar] = Field(default_factory=dict)
    threshold: str
    reason: str | None = None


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
