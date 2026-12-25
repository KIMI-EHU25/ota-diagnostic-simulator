"""Explainable but storage-neutral diagnostic result types."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any, Literal, NoReturn, Self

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


# ---------------------------------------------------------------- assessment


class Assessment(StrEnum):
    ABNORMAL = "ABNORMAL"
    NORMAL_SUPPORTED = "NORMAL_SUPPORTED"
    OBSERVING = "OBSERVING"
    UNKNOWN = "UNKNOWN"


RULES = (
    "TELEMETRY_STALE",
    "EXCESSIVE_RETRIES",
    "DOWNLOAD_STALLED",
    "NETWORK_THROUGHPUT_LOW",
    "PROGRESS_REPORTING_MISMATCH",
)
DOWNLOAD_RULES = RULES[2:]

CheckCode = Literal[
    "TELEMETRY_STALE",
    "EXCESSIVE_RETRIES",
    "DOWNLOAD_STALLED",
    "NETWORK_THROUGHPUT_LOW",
    "PROGRESS_REPORTING_MISMATCH",
    "FINAL_REPORT",
    "COVERAGE",
]
CheckResult = Literal[
    "PASSED",
    "PENDING",
    "FAILED",
    "NOT_COMPLETED",
    "UNAVAILABLE",
    "NOT_APPLICABLE",
    "NO_MONITOR",
]
CheckReason = Literal[
    "CONDITION_FALSE",
    "CONDITION_HOLDS",
    "FINDING_OPEN",
    "WINDOW_FILLING",
    "FIRST_REPORT_AFTER_GAP",
    "BYTES_FELL",
    "NO_TRANSFER",
    "INTERVAL_WITHOUT_BYTES",
    "RETRIES_PARTLY_UNSEEN",
    "NO_REPORT_YET",
    "REPORTS_STALE",
    "NOT_CONNECTED",
    "OTHER_STAGE",
    "PACKAGE_COMPLETE",
    "RUN_ENDED",
    "STAGE_WITHOUT_RULE",
    "CONNECTION_LOST_WITHOUT_RULE",
    "PACKAGE_COMPLETE_WITHOUT_RULE",
    "DISPLAY_AHEAD_WITHOUT_RULE",
    "PATTERN_WITHOUT_RULE",
    "REPORTED_COMPLETED",
    "REPORTED_FAILED",
    "REPORTED_CANCELLED",
]


class Check(BaseModel):
    """One line of the present assessment. Every field is derived from rules."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: CheckCode
    result: CheckResult
    reason_code: CheckReason
    reason: str = Field(min_length=1, max_length=600)
    window_start_sim_ms: int | None = Field(default=None, ge=0)
    required_ms: int | None = Field(default=None, ge=0)
    occurrence_id: str | None = None

    @model_validator(mode="after")
    def validate_window_and_finding(self) -> Self:
        windowed = self.result == "PENDING" or self.reason_code == "WINDOW_FILLING"
        if windowed != (self.window_start_sim_ms is not None) or windowed != (
            self.required_ms is not None
        ):
            raise ValueError(
                "a window has start and required time; only a running or filling window has them"
            )
        if self.code in RULES and (self.result == "FAILED") != (self.occurrence_id is not None):
            raise ValueError("a failed rule names its finding")
        if self.code == "COVERAGE" and self.occurrence_id is not None:
            raise ValueError("no finding belongs to COVERAGE")
        if (
            self.code == "FINAL_REPORT"
            and self.occurrence_id is not None
            and self.result != "FAILED"
        ):
            raise ValueError("only a failed final report names a finding")
        return self


# The binding table: which result, with which reason, is possible in which
# situation. One table for snapshots, events, comparison and report.
_open = {"FAILED": {"FINDING_OPEN"}}
_fresh = {"PASSED": {"CONDITION_FALSE"}}


def _na(why: str) -> dict[str, set[str]]:
    return {"NOT_APPLICABLE": {why}}


def _un(why: str) -> dict[str, set[str]]:
    return {"UNAVAILABLE": {why}}


_retry = {**_fresh, **_open, "NOT_COMPLETED": {"RETRIES_PARTLY_UNSEEN"}}
_stall = {
    **_fresh,
    **_open,
    "PENDING": {"CONDITION_HOLDS"},
    "NOT_COMPLETED": {"FIRST_REPORT_AFTER_GAP", "BYTES_FELL"},
}
_rate = {
    **_fresh,
    **_open,
    "PENDING": {"CONDITION_HOLDS"},
    "NOT_COMPLETED": {"WINDOW_FILLING", "NO_TRANSFER", "INTERVAL_WITHOUT_BYTES"},
    "UNAVAILABLE": {"PATTERN_WITHOUT_RULE"},
}
_disp = {
    **_fresh,
    **_open,
    "PENDING": {"CONDITION_HOLDS"},
    "NOT_COMPLETED": {"NO_TRANSFER"},
}
SITUATIONS: dict[str, tuple[dict[str, set[str]], ...]] = {
    "NO_REPORT_YET": (
        {**_un("NO_REPORT_YET"), **_open},
        *[_un("NO_REPORT_YET")] * 4,
    ),
    "REPORTS_STALE": (_open, *[_un("REPORTS_STALE")] * 4),
    "DOWNLOADING": (_fresh, _retry, _stall, _rate, _disp),
    "DISPLAY_AHEAD": (_fresh, _retry, _stall, _rate, {**_fresh, **_open}),
    "PACKAGE_COMPLETE": (
        _fresh,
        _retry,
        *[{**_na("PACKAGE_COMPLETE"), **_open}] * 2,
        _disp,
    ),
    "NOT_CONNECTED": (
        _fresh,
        _retry,
        *[{**_un("NOT_CONNECTED"), **_open}] * 3,
    ),
    "OTHER_STAGE": (
        _fresh,
        _retry,
        *[{**_na("OTHER_STAGE"), **_open}] * 3,
    ),
    "FINAL_COMPLETED": (_na("RUN_ENDED"), *[{**_na("RUN_ENDED"), **_open}] * 4),
    "FINAL_FAILED": (_na("RUN_ENDED"),) * 5,
    "FINAL_CANCELLED": (_na("RUN_ENDED"),) * 5,
}
SIXTH: dict[str, tuple[str, str, str]] = {
    "DISPLAY_AHEAD": ("COVERAGE", "NO_MONITOR", "DISPLAY_AHEAD_WITHOUT_RULE"),
    "PACKAGE_COMPLETE": ("COVERAGE", "NO_MONITOR", "PACKAGE_COMPLETE_WITHOUT_RULE"),
    "NOT_CONNECTED": ("COVERAGE", "NO_MONITOR", "CONNECTION_LOST_WITHOUT_RULE"),
    "OTHER_STAGE": ("COVERAGE", "NO_MONITOR", "STAGE_WITHOUT_RULE"),
    "FINAL_COMPLETED": ("FINAL_REPORT", "PASSED", "REPORTED_COMPLETED"),
    "FINAL_FAILED": ("FINAL_REPORT", "FAILED", "REPORTED_FAILED"),
    "FINAL_CANCELLED": ("FINAL_REPORT", "UNAVAILABLE", "REPORTED_CANCELLED"),
}
WINDOWS = {
    ("DOWNLOAD_STALLED", "PENDING"): "download_stalled_after_ms",
    ("NETWORK_THROUGHPUT_LOW", "PENDING"): "throughput_low_sustained_ms",
    ("NETWORK_THROUGHPUT_LOW", "NOT_COMPLETED"): "throughput_low_window_ms",
    ("PROGRESS_REPORTING_MISMATCH", "PENDING"): "progress_mismatch_sustained_ms",
}


def situation_of_checks(checks: Sequence[Check]) -> str:
    """The binding-table row that belongs to a published check list."""

    if len(checks) == 6:
        for key, value in SIXTH.items():
            if (checks[5].code, checks[5].result, checks[5].reason_code) == value:
                return key
        raise ValueError("sixth entry")
    if checks[0].result == "PASSED":
        return "DOWNLOADING"
    if checks[1].reason_code == "NO_REPORT_YET":
        return "NO_REPORT_YET"
    return "REPORTS_STALE"


def aggregate(checks: Sequence[Check], suspended: bool) -> Assessment:
    """The decision table. First line that fits. Works on the published answer alone."""

    r = {c.code: c.result for c in checks}
    values = set(r.values())
    ended = "FINAL_REPORT" in r
    if r.get("FINAL_REPORT") == "FAILED":
        return Assessment.ABNORMAL
    if r["TELEMETRY_STALE"] in ("FAILED", "UNAVAILABLE"):
        return Assessment.UNKNOWN
    if "FAILED" in values:
        return Assessment.ABNORMAL
    if values & {"UNAVAILABLE", "NO_MONITOR"} or (ended and suspended):
        return Assessment.UNKNOWN
    if values & {"PENDING", "NOT_COMPLETED"} or suspended:
        return Assessment.OBSERVING
    if r.get("FINAL_REPORT") == "PASSED" or all(r[k] == "PASSED" for k in DOWNLOAD_RULES):
        return Assessment.NORMAL_SUPPORTED
    return Assessment.UNKNOWN


def summaries(situation: str, checks: Sequence[Check], suspended: bool) -> set[str]:
    """The summary values the engine that goes with these checks may publish."""

    if situation == "FINAL_FAILED":
        return {"CONFIRMED_FAILURE"}
    if situation in ("NO_REPORT_YET", "REPORTS_STALE"):
        return {"INSUFFICIENT_EVIDENCE"}
    if any(c.result == "FAILED" for c in checks):
        return {"ABNORMAL_OBSERVATION"}
    if suspended:
        return {"INSUFFICIENT_EVIDENCE"}
    return (
        {"NORMAL_OPERATION"}
        if situation.startswith("FINAL")
        else {
            "NORMAL_OPERATION",
            "INSUFFICIENT_EVIDENCE",
        }
    )


class AssessmentBody(BaseModel):
    """Payload of the ASSESSMENT_CHANGED event; no running number."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    summary: SummaryCode
    summary_detail: str = Field(min_length=1, max_length=600)
    summary_evidence_grade: EvidenceGrade
    assessment: Assessment
    checks: tuple[Check, ...] = Field(min_length=5, max_length=6)
    suspended: tuple[str, ...]

    @model_validator(mode="after")
    def validate_assessment(self) -> Self:
        if tuple(c.code for c in self.checks[:5]) != RULES:
            raise ValueError("the five rules come first, in the fixed order")
        situation = situation_of_checks(self.checks)
        for check, allowed in zip(self.checks, SITUATIONS[situation], strict=False):
            if check.reason_code not in allowed.get(check.result, ()):
                raise ValueError(
                    f"{check.code} cannot be {check.result} ({check.reason_code}) "
                    f"in the situation {situation}"
                )
        if aggregate(self.checks, bool(self.suspended)) is not self.assessment:
            raise ValueError("assessment does not follow from the checks")
        if self.summary.value not in summaries(situation, self.checks, bool(self.suspended)):
            raise ValueError("assessment contradicts the summary")
        if (self.summary_evidence_grade == EvidenceGrade.INSUFFICIENT) != (
            self.summary == SummaryCode.INSUFFICIENT_EVIDENCE
        ) or (
            self.summary in (SummaryCode.CONFIRMED_FAILURE, SummaryCode.NORMAL_OPERATION)
            and self.summary_evidence_grade != EvidenceGrade.STRONG
        ):
            raise ValueError("grade contradicts the summary")
        named = [c.occurrence_id for c in self.checks if c.occurrence_id]
        if len(set(named)) != len(named):
            raise ValueError("the same finding twice")
        if self.suspended and situation in ("FINAL_FAILED", "FINAL_CANCELLED"):
            raise ValueError("this final report closes every finding")
        return self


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
    assessment: Assessment
    checks: tuple[Check, ...] = Field(min_length=5, max_length=6)
    suspended: tuple[str, ...]

    @model_validator(mode="after")
    def validate_assessment(self) -> Self:
        if tuple(c.code for c in self.checks[:5]) != RULES:
            raise ValueError("the five rules come first, in the fixed order")
        situation = situation_of_checks(self.checks)
        for check, allowed in zip(self.checks, SITUATIONS[situation], strict=False):
            if check.reason_code not in allowed.get(check.result, ()):
                raise ValueError(
                    f"{check.code} cannot be {check.result} ({check.reason_code}) "
                    f"in the situation {situation}"
                )
        if aggregate(self.checks, bool(self.suspended)) is not self.assessment:
            raise ValueError("assessment does not follow from the checks")
        if self.summary.value not in summaries(situation, self.checks, bool(self.suspended)):
            raise ValueError("assessment contradicts the summary")
        if (self.summary_evidence_grade == EvidenceGrade.INSUFFICIENT) != (
            self.summary == SummaryCode.INSUFFICIENT_EVIDENCE
        ) or (
            self.summary in (SummaryCode.CONFIRMED_FAILURE, SummaryCode.NORMAL_OPERATION)
            and self.summary_evidence_grade != EvidenceGrade.STRONG
        ):
            raise ValueError("grade contradicts the summary")
        named = [c.occurrence_id for c in self.checks if c.occurrence_id]
        if len(set(named)) != len(named):
            raise ValueError("the same finding twice")
        if self.suspended and situation in ("FINAL_FAILED", "FINAL_CANCELLED"):
            raise ValueError("this final report closes every finding")
        open_ids = {f.occurrence_id for f in self.findings if f.status is FindingStatus.OPEN}
        if set(named) != open_ids:
            raise ValueError("open findings and failed checks differ")
        by_id = {f.occurrence_id: f for f in self.findings}
        for check in self.checks:
            if check.occurrence_id is None:
                continue
            expected_code = "VERIFICATION_FAILED" if check.code == "FINAL_REPORT" else check.code
            if by_id[check.occurrence_id].code != expected_code:
                raise ValueError("a check names the finding of another rule")
        if set(self.suspended) != {
            f.occurrence_id for f in self.findings if f.status is FindingStatus.SUSPENDED
        }:
            raise ValueError("suspended findings differ")
        if self.summary == SummaryCode.ABNORMAL_OBSERVATION:
            rank = {
                EvidenceGrade.INSUFFICIENT: 0,
                EvidenceGrade.LIMITED: 1,
                EvidenceGrade.MODERATE: 2,
                EvidenceGrade.STRONG: 3,
            }
            best = max(
                (f.evidence_grade for f in self.findings if f.status is FindingStatus.OPEN),
                key=rank.__getitem__,
            )
            if self.summary_evidence_grade is not best:
                raise ValueError("grade is the best one of the open findings")
        return self

    def to_assessment_body(self) -> AssessmentBody:
        """Return the event/report payload for this result."""

        return AssessmentBody(
            summary=self.summary,
            summary_detail=self.summary_detail,
            summary_evidence_grade=self.summary_evidence_grade,
            assessment=self.assessment,
            checks=self.checks,
            suspended=self.suspended,
        )

    def finding(self, code: str) -> Finding | None:
        current = [finding for finding in self.findings if finding.code == code]
        return current[-1] if current else None

    @property
    def evidence_grade(self) -> EvidenceGrade:
        """Alias for the session summary's evidence grade."""

        return self.summary_evidence_grade
