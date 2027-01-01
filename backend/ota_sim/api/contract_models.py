"""Published contract models for technician answers.

This module is the product copy of the contract models: the
published snapshot, telemetry page, event, stream, comparison, report and ground-truth
answers plus the shared readings, findings, policy and problem models. The device
protocol and the reference ``PUBLISHED`` shortcut are not part of this copy.

Every model refuses unknown fields. Units are part of the field name. Decimals travel
as text. Times: ``*_sim_ms`` is virtual time of the session; ``*_at`` is UTC.
"""

from __future__ import annotations

import itertools
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum
from types import SimpleNamespace
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)


class M(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


Ms = Annotated[StrictInt, Field(ge=0, le=2_147_483_647)]
Count = Annotated[StrictInt, Field(ge=0)]
Dec = Annotated[
    str, StringConstraints(pattern=r"^(0|[1-9]\d{0,11})(\.\d{0,11}[1-9])?$")
]  # one way to write a number
Pct = Annotated[
    str, StringConstraints(pattern=r"^(100|(0|[1-9]\d?)(\.\d{0,11}[1-9])?)$")
]  # 0 to 100
Hash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Text = Annotated[str, Field(min_length=1, max_length=600)]
Speed = Literal[1, 5, 10, 30, 60, 120, "instant"]
RunnerState = Literal[
    "CREATED", "RUNNING", "OPERATOR_PAUSED", "RESTART_PAUSED", "FINISHED", "CANCELLED"
]
Outcome = Literal["PENDING", "COMPLETED", "FAILED", "CANCELLED", "UNCONFIRMED"]
Stage = Literal[
    "IDLE",
    "UPDATE_AVAILABLE",
    "PRECHECK",
    "CONNECTING",
    "DOWNLOADING",
    "TRANSFER_PAUSED",
    "RETRY_WAIT",
    "VERIFYING",
    "READY_TO_INSTALL",
    "INSTALLING",
    "POST_INSTALL_CHECK",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
]
FailureCode = Literal[
    "PRECHECK_FAILED",
    "STORAGE_INSUFFICIENT",
    "TRANSFER_TIMEOUT",
    "RETRY_EXHAUSTED",
    "VERIFICATION_FAILED",
    "INSTALLATION_FAILED",
    "POST_INSTALL_CHECK_FAILED",
]  # what a vehicle may report
FINAL_STAGES = ("COMPLETED", "FAILED", "CANCELLED")
Grade = Literal["STRONG", "MODERATE", "LIMITED", "INSUFFICIENT"]
FindingCode = Literal[
    "TELEMETRY_STALE",
    "DOWNLOAD_STALLED",
    "NETWORK_THROUGHPUT_LOW",
    "PROGRESS_REPORTING_MISMATCH",
    "EXCESSIVE_RETRIES",
    "VERIFICATION_FAILED",
]


# ------------------------------------------------------------------ present assessment: assessment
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
Result = Literal[
    "PASSED", "PENDING", "FAILED", "NOT_COMPLETED", "UNAVAILABLE", "NOT_APPLICABLE", "NO_MONITOR"
]
Reason = Literal[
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


class Check(M):
    code: CheckCode
    result: Result
    reason_code: Reason
    reason: Text
    window_start_sim_ms: Ms | None
    required_ms: Ms | None
    occurrence_id: str | None = None

    @model_validator(mode="after")
    def _ok(self):
        windowed = self.result == "PENDING" or self.reason_code == "WINDOW_FILLING"
        if windowed != (self.window_start_sim_ms is not None) or windowed != (
            self.required_ms is not None
        ):
            raise ValueError(
                "a window has start and required time; only a running or filling window has them"
            )
        if self.code in RULES and (self.result == "FAILED") != (self.occurrence_id is not None):
            raise ValueError("a failed rule names its finding")
        if (self.code == "COVERAGE" and self.occurrence_id is not None) or (
            self.code == "FINAL_REPORT"
            and self.occurrence_id is not None
            and self.result != "FAILED"
        ):
            raise ValueError("no finding belongs here")
        return self


# The binding table: which result, with which reason, is possible in which situation.
# One table for snapshots, events, comparison and report.
_open, _fresh = {"FAILED": {"FINDING_OPEN"}}, {"PASSED": {"CONDITION_FALSE"}}


def _na(why):
    return {"NOT_APPLICABLE": {why}}


def _un(why):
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
_disp = {**_fresh, **_open, "PENDING": {"CONDITION_HOLDS"}, "NOT_COMPLETED": {"NO_TRANSFER"}}
SITUATIONS = {  # five entries: reports, retries, stall, rate, display
    "NO_REPORT_YET": ({**_un("NO_REPORT_YET"), **_open}, *[_un("NO_REPORT_YET")] * 4),
    "REPORTS_STALE": (_open, *[_un("REPORTS_STALE")] * 4),
    "DOWNLOADING": (_fresh, _retry, _stall, _rate, _disp),
    "DISPLAY_AHEAD": (_fresh, _retry, _stall, _rate, {**_fresh, **_open}),
    "PACKAGE_COMPLETE": (_fresh, _retry, *[{**_na("PACKAGE_COMPLETE"), **_open}] * 2, _disp),
    "NOT_CONNECTED": (_fresh, _retry, *[{**_un("NOT_CONNECTED"), **_open}] * 3),
    "OTHER_STAGE": (_fresh, _retry, *[{**_na("OTHER_STAGE"), **_open}] * 3),
    "FINAL_COMPLETED": (_na("RUN_ENDED"), *[{**_na("RUN_ENDED"), **_open}] * 4),
    "FINAL_FAILED": (_na("RUN_ENDED"),)
    * 5,  # the engine has closed every finding of the five rules
    "FINAL_CANCELLED": (_na("RUN_ENDED"),) * 5,
}
SIXTH = {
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


def situation_of_checks(checks) -> str:
    if len(checks) == 6:
        for k, v in SIXTH.items():
            if (checks[5].code, checks[5].result, checks[5].reason_code) == v:
                return k
        raise ValueError("sixth entry")
    return (
        "DOWNLOADING"
        if checks[0].result == "PASSED"
        else "NO_REPORT_YET"
        if checks[1].reason_code == "NO_REPORT_YET"
        else "REPORTS_STALE"
    )


def aggregate(checks, suspended: bool) -> Assessment:
    """The decision table. First line that fits. Works on the published answer alone."""
    r = {c.code: c.result for c in checks}
    v = set(r.values())
    ended = "FINAL_REPORT" in r
    if r.get("FINAL_REPORT") == "FAILED":
        return Assessment.ABNORMAL  # 1
    if r["TELEMETRY_STALE"] in ("FAILED", "UNAVAILABLE"):
        return Assessment.UNKNOWN  # 2
    if "FAILED" in v:
        return Assessment.ABNORMAL  # 3
    if v & {"UNAVAILABLE", "NO_MONITOR"} or (ended and suspended):
        return Assessment.UNKNOWN  # 4
    if v & {"PENDING", "NOT_COMPLETED"} or suspended:
        return Assessment.OBSERVING  # 5
    if r.get("FINAL_REPORT") == "PASSED" or all(r[k] == "PASSED" for k in DOWNLOAD_RULES):
        return Assessment.NORMAL_SUPPORTED  # 6
    return Assessment.UNKNOWN  # 7


def summaries(situation: str, checks, suspended: bool) -> set[str]:
    """The summary of the engine that goes with the checks.

    Two are possible only while the second fresh report is missing.
    """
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
        else {"NORMAL_OPERATION", "INSUFFICIENT_EVIDENCE"}
    )


class AssessmentBody(M):
    """Payload of the event ASSESSMENT_CHANGED.

    Written when anything in it changes, so it holds no running number.
    """

    summary: Literal[
        "CONFIRMED_FAILURE", "INSUFFICIENT_EVIDENCE", "ABNORMAL_OBSERVATION", "NORMAL_OPERATION"
    ]
    summary_detail: Text
    summary_evidence_grade: Grade
    assessment: Assessment
    checks: tuple[Check, ...] = Field(min_length=5, max_length=6)
    suspended: tuple[str, ...]

    @model_validator(mode="after")
    def _ok(self):
        if tuple(c.code for c in self.checks[:5]) != RULES:
            raise ValueError("the five rules come first, in the fixed order")
        k = situation_of_checks(self.checks)
        for c, allowed in zip(self.checks, SITUATIONS[k], strict=False):
            if c.reason_code not in allowed.get(c.result, ()):
                raise ValueError(
                    f"{c.code} cannot be {c.result} ({c.reason_code}) in the situation {k}"
                )
        want = aggregate(self.checks, bool(self.suspended))
        if want is not self.assessment:
            raise ValueError(f"assessment does not follow from the checks: {want}")
        if self.summary not in summaries(k, self.checks, bool(self.suspended)):
            raise ValueError("assessment contradicts the summary")
        if (self.summary_evidence_grade == "INSUFFICIENT") != (
            self.summary == "INSUFFICIENT_EVIDENCE"
        ) or (
            self.summary in ("CONFIRMED_FAILURE", "NORMAL_OPERATION")
            and self.summary_evidence_grade != "STRONG"
        ):
            raise ValueError("grade contradicts the summary")
        named = [c.occurrence_id for c in self.checks if c.occurrence_id] + list(self.suspended)
        if len(set(named)) != len(named):
            raise ValueError("the same finding twice")
        if self.suspended and k in ("FINAL_FAILED", "FINAL_CANCELLED"):
            raise ValueError("this final report closes every finding")
        return self


Compared = dict[
    Literal[
        "age_ms",
        "connected",
        "continuing_progress",
        "displayed_progress_pct",
        "expected_heartbeat_ms",
        "failure_code",
        "first_report_sim_ms",
        "fresh_reports",
        "gap_pp",
        "last_report_sim_ms",
        "last_reported_stage",
        "mean_mbps",
        "reports_in_window",
        "retained_bytes",
        "retained_progress_pct",
        "retries_in_window",
        "sample_count",
        "sim_ms",
        "spacing_ms",
        "stage",
        "stale_after_ms",
        "terminal_stage",
        "threshold_gt",
        "throughput_mbps",
        "unchanged_elapsed_ms",
        "window_end_report_sim_ms",
        "window_ms",
    ],
    Annotated[str, Field(max_length=64)] | int | bool | None,
]  # the closed list of what an engine rule may name


def compared_ok(v: dict, now: int):
    """values with a closed meaning keep it, and nothing is later than the moment"""
    if any(
        isinstance(v.get(k), int) and v[k] > now
        for k in ("sim_ms", "last_report_sim_ms", "window_end_report_sim_ms")
    ):
        raise ValueError("compared values from the future")
    # A selection of reports is described by its number, its begin and its end together.
    n, a, b = (v.get(k) for k in ("reports_in_window", "first_report_sim_ms", "last_report_sim_ms"))
    if (n is None) != (a is None) or (n is not None and (b is None or n < 2 or a > b)):
        raise ValueError("a selection of reports without its whole window")
    if (v.get("failure_code") is not None and v["failure_code"] not in FailureCode.__args__) or any(
        v.get(k) is not None and v[k] not in Stage.__args__
        for k in ("stage", "last_reported_stage", "terminal_stage")
    ):
        raise ValueError("unknown failure code or stage")


class EvidenceEntry(M):
    phase: Literal[
        "FINDING_OPENED",
        "FINDING_SUSPENDED",
        "FINDING_RESUMED",
        "FINDING_RECOVERED",
        "FINDING_ENDED_UNRESOLVED",
    ]
    sim_ms: Ms
    sample_refs: tuple[Annotated[int, Field(ge=1)], ...] = Field(max_length=16)
    compared_values: Compared
    threshold: Text
    reason: Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")] | None


FINDING_STATUS = {
    "FINDING_OPENED": "OPEN",
    "FINDING_SUSPENDED": "SUSPENDED",
    "FINDING_RESUMED": "OPEN",
    "FINDING_RECOVERED": "RESOLVED",
    "FINDING_ENDED_UNRESOLVED": "ENDED_UNRESOLVED",
}
KIND_OF = {
    "TELEMETRY_STALE": ("MEDIUM", "OBSERVABILITY_GAP"),
    "DOWNLOAD_STALLED": ("HIGH", "OBSERVED_SYMPTOM"),
    "NETWORK_THROUGHPUT_LOW": ("MEDIUM", "OBSERVED_SYMPTOM"),
    "PROGRESS_REPORTING_MISMATCH": ("MEDIUM", "OBSERVED_SYMPTOM"),
    "EXCESSIVE_RETRIES": ("MEDIUM", "OBSERVED_SYMPTOM"),
    "VERIFICATION_FAILED": ("CRITICAL", "OBSERVED_SYMPTOM"),
}


class Finding(M):
    """DIA-12. present_support says whether the finding holds now; history is never rewritten."""

    occurrence_id: str
    code: FindingCode
    scope: Literal["session"]
    classification: Literal["OBSERVED_SYMPTOM", "POSSIBLE_CONTRIBUTOR", "OBSERVABILITY_GAP"]
    severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"]
    evidence_grade: Grade
    status: Literal["OPEN", "SUSPENDED", "RESOLVED", "ENDED_UNRESOLVED"]
    status_reason: Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")] | None
    present_support: Literal["CONFIRMED", "NOT_CONFIRMED", "OPEN_AT_END", "CLOSED"]
    first_seen_sim_ms: Ms
    detected_sim_ms: Ms
    last_seen_sim_ms: Ms
    resolved_sim_ms: Ms | None
    resolution: Literal["RECOVERED", "ENDED_UNRESOLVED"] | None
    sample_refs: tuple[Annotated[int, Field(ge=1)], ...] = Field(max_length=16)
    compared_values: Compared
    threshold: Text
    suggested_next_check: Text
    uncertainty: Text
    policy_version: str
    evidence_history: tuple[EvidenceEntry, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _ok(self):
        if self.present_support not in {
            "OPEN": ("CONFIRMED", "OPEN_AT_END"),
            "SUSPENDED": ("NOT_CONFIRMED",),
        }.get(self.status, ("CLOSED",)):
            raise ValueError("present_support follows from status")
        if (self.status in ("RESOLVED", "ENDED_UNRESOLVED")) != (
            self.resolved_sim_ms is not None and self.resolution is not None
        ):
            raise ValueError("closed findings have time and kind of the end")
        if (self.status == "ENDED_UNRESOLVED" and self.resolution != "ENDED_UNRESOLVED") or (
            self.status == "RESOLVED" and self.resolution != "RECOVERED"
        ):
            raise ValueError("resolution")
        if not self.first_seen_sim_ms <= self.detected_sim_ms <= self.last_seen_sim_ms:
            raise ValueError("times out of order")
        if self.resolved_sim_ms is not None and self.resolved_sim_ms < self.detected_sim_ms:
            raise ValueError("closed before it was found")
        h = [e.sim_ms for e in self.evidence_history]
        if (
            h != sorted(h)
            or self.evidence_history[0].phase != "FINDING_OPENED"
            or h[0] != self.detected_sim_ms
        ):
            raise ValueError("history: opened first, then in order")
        now = "NEW"
        for e in self.evidence_history:
            if now not in {
                "FINDING_OPENED": ("NEW",),
                "FINDING_SUSPENDED": ("OPEN",),
                "FINDING_RESUMED": ("SUSPENDED",),
            }.get(e.phase, ("OPEN", "SUSPENDED")):
                raise ValueError("history: impossible step")
            now = FINDING_STATUS[e.phase]
            compared_ok(e.compared_values, e.sim_ms)
        if now != self.status:
            raise ValueError("history: the last step does not lead to the status")
        if self.resolved_sim_ms is not None and self.resolved_sim_ms != h[-1]:
            raise ValueError("history: another time of the end")
        if (self.severity, self.classification) != KIND_OF[self.code]:
            raise ValueError("severity and classification are fixed for each code (DIA-12)")
        return self


class Policy(M):
    version: str
    hash: Hash
    parameters: dict[str, str | int]  # every number of the policy, unit in the name (DIA-01)


# --------------------------------------------------------- shared: reading, session, snapshot


class Last[T](M):
    value: T
    at_sim_ms: Ms


class Reading[T](M):
    """A measured value.

    CURRENT: value is measured now, zero is a measured zero. UNKNOWN: not known now,
    ``last`` is history. NOT_APPLICABLE: has no meaning in this stage. NOT_REPORTED:
    the vehicle did not send it.
    """

    state: Literal["CURRENT", "UNKNOWN", "NOT_APPLICABLE", "NOT_REPORTED"]
    value: T | None
    at_sim_ms: Ms | None
    last: Last[T] | None

    @model_validator(mode="after")
    def _ok(self):
        if self.state == "CURRENT":
            if self.value is None or self.at_sim_ms is None or self.last is not None:
                raise ValueError("CURRENT needs value and time, and no history")
        elif self.value is not None or self.at_sim_ms is not None:
            raise ValueError("only CURRENT carries a value")
        if self.state in ("NOT_APPLICABLE", "NOT_REPORTED") and self.last is not None:
            raise ValueError("no history here")
        return self


class Readings(M):
    stage: Reading[Stage]
    owner_display_pct: Reading[Pct]
    received_progress_pct: Reading[Pct]
    retained_bytes: Reading[Count]
    package_size_bytes: Reading[Annotated[StrictInt, Field(gt=0)]]
    throughput_mbps: Reading[Dec]
    connected: Reading[bool]
    retries: Reading[Count]
    latency_ms: Reading[Count]
    storage_available_bytes: Reading[Count]
    reported_version: Reading[Name]
    eta_ms: Reading[Count]


class Session(M):
    id: UUID
    vehicle_id: UUID
    synthetic_code: Name
    vehicle_profile: Name
    starting_version: Name
    target_version: Name
    runner_state: RunnerState
    pause_reason: (
        Literal[
            "OPERATOR",
            "BARRIER",
            "BACKEND_RESTART",
            "DATABASE_LOST",
            "SESSION_ERROR",
            "STATE_UNREADABLE",
        ]
        | None
    )
    speed: Speed
    requested_speed: Speed
    achieved_speed: float | None
    sim_ms: Ms
    last_event_id: Count
    event_numbering: Literal["public-1"]
    observed_outcome: Outcome
    duplicate_count: Count
    late_count: Count
    policy_hash: Hash
    engine_version: str
    created_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None

    @model_validator(mode="after")
    def _ok(self):
        want = {
            "OPERATOR_PAUSED": ("OPERATOR", "BARRIER"),
            "RESTART_PAUSED": (
                "BACKEND_RESTART",
                "DATABASE_LOST",
                "SESSION_ERROR",
                "STATE_UNREADABLE",
            ),
        }.get(self.runner_state, (None,))
        if self.pause_reason not in want:
            raise ValueError("pause reason of another state")
        if self.achieved_speed is not None and self.runner_state != "RUNNING":
            raise ValueError("only a running session has an achieved speed")
        return self


class Evidence(M):
    state: Literal[
        "CURRENT", "STALE", "NONE", "FINAL", "ENDED"
    ]  # ENDED: the simulation is over and no final report came
    last_report_source_sim_ms: Ms | None
    last_report_delivered_sim_ms: Ms | None
    age_ms: Ms | None
    download_started_sim_ms: Ms | None

    @model_validator(mode="after")
    def _ok(self):
        if (self.state == "NONE") != (self.last_report_source_sim_ms is None):
            raise ValueError("NONE means no report")
        if (self.age_ms is None) != (self.state in ("NONE", "FINAL")):
            raise ValueError("age: a final report does not age")
        if self.state == "NONE" and (
            self.last_report_delivered_sim_ms is not None
            or self.download_started_sim_ms is not None
        ):
            raise ValueError("times without a report")
        if self.state != "NONE" and (
            self.last_report_delivered_sim_ms is None
            or self.last_report_delivered_sim_ms < self.last_report_source_sim_ms
        ):
            raise ValueError("delivered before measured")
        if (
            self.download_started_sim_ms is not None
            and self.download_started_sim_ms > self.last_report_source_sim_ms
        ):
            raise ValueError("download started after the last report")
        return self


class Past(M):
    """an answer that was given earlier and does not hold for the present"""

    diagnosis: AssessmentBody
    event_id: Annotated[StrictInt, Field(ge=1)]
    since_sim_ms: Ms


def received_pct(retained: int, size: int) -> str:
    """the only way to make received_progress_pct: from the bytes, rounded down to 0.001"""
    return format(
        (Decimal(retained) * 100 / size)
        .quantize(Decimal("0.001"), rounding=ROUND_DOWN)
        .normalize(),
        "f",
    )


def gap_pp(retained: int, size: int, display: str) -> Decimal:
    return Decimal(retained) * 100 / size - Decimal(
        display
    )  # exact, never from the rounded percentage


def situation(
    state: str, stage=None, connected=None, retained=None, size=None, display=None
) -> str:
    """The row of the binding table that belongs to the evidence and the last report."""
    if state in ("NONE", "STALE"):
        return {"NONE": "NO_REPORT_YET", "STALE": "REPORTS_STALE"}[state]
    if stage in FINAL_STAGES:
        return "FINAL_" + stage
    if stage != "DOWNLOADING":
        return "OTHER_STAGE"
    if not connected:
        return "NOT_CONNECTED"
    if retained >= size:
        return "PACKAGE_COMPLETE"
    return "DISPLAY_AHEAD" if gap_pp(retained, size, display) < -10 else "DOWNLOADING"


def unbroken_since(download_started, findings, now, gaps=()) -> int | None:
    """Earliest moment from which the reports of the download can have been unbroken.

    Its start, the first fresh report after the last silence, and in a report the end
    of the last gap. A single lost report resets a window too. A snapshot holds no
    trace of it; the engine and the report know it.
    """
    if download_started is None:
        return None
    t = [download_started] + [
        g.to_source_sim_ms
        for g in gaps
        if g.to_source_sim_ms is not None and g.to_source_sim_ms <= now
    ]
    for f in findings:
        for h in f.evidence_history:
            v = h.compared_values
            if (
                f.code == "TELEMETRY_STALE"
                and h.phase == "FINDING_RECOVERED"
                and h.sim_ms <= now
                and all(
                    isinstance(v.get(k), int)
                    for k in ("last_report_sim_ms", "fresh_reports", "spacing_ms")
                )
            ):
                t.append(v["last_report_sim_ms"] - v["spacing_ms"] * (v["fresh_reports"] - 1))
    return max(t)


def long_enough(checks, last_source: int, since: int | None, P: dict, eta: bool = False):
    """Every result needs the time in which it could be observed.

    Used for snapshot, comparison, stream, report and the state at the barrier.
    """
    stall, rate = checks[2], checks[3]
    seen = None if since is None else last_source - since
    if (
        rate.result in ("PASSED", "PENDING")
        or rate.reason_code in ("NO_TRANSFER", "INTERVAL_WITHOUT_BYTES", "PATTERN_WITHOUT_RULE")
        or eta
    ) and (seen is None or seen < P["throughput_low_window_ms"]):
        raise ValueError("a rate or a remaining time without its complete window")
    if (
        rate.result == "PENDING"
        and rate.window_start_sim_ms < since + P["throughput_low_window_ms"]
    ):
        raise ValueError("slow since a moment without a complete window")
    if (stall.result in ("PASSED", "PENDING") or stall.reason_code == "BYTES_FELL") and not seen:
        raise ValueError("bytes compared with only one report")


def fits(body: AssessmentBody, k: str, now: int, P: dict, e, gap=None, since=None, eta=False):
    """Does an assessment belong to this situation, this time and this policy?"""
    if situation_of_checks(body.checks) != k:
        raise ValueError(
            f"the checks belong to the situation {situation_of_checks(body.checks)}, "
            f"but the evidence says {k}"
        )
    if k in ("DOWNLOADING", "PACKAGE_COMPLETE"):
        shown = body.checks[4].result
        if (gap <= 10 and shown not in ("PASSED", "FAILED")) or (gap > 10 and shown == "PASSED"):
            raise ValueError("display check against the gap")
    overdue = (
        e.last_report_delivered_sim_ms is not None
        and now - e.last_report_delivered_sim_ms >= P["expected_heartbeat_ms"]
    )
    for c in body.checks:
        if c.window_start_sim_ms is None:
            continue
        if c.required_ms != P[WINDOWS[c.code, c.result]]:
            raise ValueError("required time is not the one of the policy")
        if c.window_start_sim_ms > now:
            raise ValueError("something from the future")
        if since is None or c.window_start_sim_ms < since:
            raise ValueError("window before the download, or before the last silence ended")
        if c.result == "PENDING" and now - c.window_start_sim_ms >= c.required_ms and not overdue:
            raise ValueError(
                "a full window cannot be pending"
            )  # only a missing report can hold it open
        if (
            c.reason_code == "WINDOW_FILLING"
            and e.last_report_source_sim_ms - c.window_start_sim_ms >= c.required_ms
        ):
            raise ValueError("a full window cannot be filling")
    if e.last_report_source_sim_ms is not None:
        long_enough(body.checks, e.last_report_source_sim_ms, since, P, eta)


def missing_reason(started: bool, over: bool, evidence_state: str, recorded: bool) -> str | None:
    """Why there is no present diagnosis. The complete table of section 3.5."""
    if not started:
        return "NOT_STARTED"
    if not recorded:
        return "NOT_RECORDED"
    return "RUN_ENDED" if over and evidence_state != "FINAL" else None


OUTCOMES = {
    "CREATED": ("PENDING",),
    "RUNNING": ("PENDING",),
    "OPERATOR_PAUSED": ("PENDING",),
    "RESTART_PAUSED": ("PENDING",),
    "FINISHED": ("COMPLETED", "FAILED", "CANCELLED", "UNCONFIRMED"),
    "CANCELLED": ("PENDING",),
}


def consistent(
    S, NOW, H, e, readings, policy, diagnosis, missing, past, findings, event_id, since, gaps=()
):
    """Every rule between the fields of an answer.

    Snapshot (GET diagnostics, comparison, stream) and report use this one function.
    It refuses contradictions between parts of an answer. It does not judge strange
    reports of a vehicle, and it does not compare UTC times, which come from two
    clocks.
    """
    R = {k: getattr(readings, k) for k in Readings.model_fields}
    P = policy.parameters
    over = S.runner_state in ("FINISHED", "CANCELLED")
    started = S.started_at is not None

    def no(x, t):
        if x:
            raise ValueError(t)

    # 1. the session
    no(
        S.observed_outcome not in OUTCOMES[S.runner_state],
        "outcome does not fit the state of the simulation",
    )
    no(over != (S.finished_at is not None), "an ended simulation has an end time, no other has")
    no(
        (S.runner_state == "CREATED" and started)
        or (not over and S.runner_state != "CREATED" and not started),
        "start time does not fit the state",
    )
    no(H < 1, "event 1 is the creation of the session")
    no(
        not started and (NOW > 0 or e.state != "NONE" or findings),
        "something happened before the start",
    )
    # 2. nothing later than the moment of the answer
    times = [
        t
        for f in findings
        for t in (f.last_seen_sim_ms, f.resolved_sim_ms, f.evidence_history[-1].sim_ms)
    ] + [
        e.last_report_source_sim_ms,
        e.last_report_delivered_sim_ms,
        since,
        past and past.since_sim_ms,
    ]
    no(any(t is not None and t > NOW for t in times), "something from the future")
    [compared_ok(f.compared_values, NOW) for f in findings]
    no(
        any(x is not None and not 1 <= x <= H for x in (event_id, past and past.event_id)),
        "refers to an event that does not exist yet",
    )
    # 3. the state of the evidence follows from reports, findings and session
    quiet = any(f.code == "TELEMETRY_STALE" and f.status == "OPEN" for f in findings)
    limit = P["expected_heartbeat_ms"] * P["telemetry_stale_after_heartbeats"]
    final = S.observed_outcome in FINAL_STAGES
    want = (
        "NONE"
        if e.last_report_source_sim_ms is None
        else "FINAL"
        if final
        else "ENDED"
        if over
        else "STALE"
        if quiet
        else "CURRENT"
    )
    no(e.state != want, f"state of the evidence: {want}")
    no(e.state == "NONE" and final, "an outcome needs a final report")
    no(final and quiet, "a final report ends the silence")
    if e.age_ms is not None:
        no(not NOW - e.last_report_source_sim_ms <= e.age_ms <= NOW, "age of the reports")
        no(not quiet and e.age_ms >= limit, "reports too old to be current")
    for f in findings:
        no(
            quiet
            and f.code == "TELEMETRY_STALE"
            and f.status == "OPEN"
            and e.age_ms is not None
            and e.last_report_delivered_sim_ms <= f.detected_sim_ms
            and f.detected_sim_ms - (NOW - e.age_ms) < limit,
            "silence found too early",
        )
    if e.state == "NONE" and started:
        no(
            quiet != (limit <= NOW),
            "no report for the whole limit is a finding, and before it is none",
        )
    # 4. readings
    now_ = e.state in ("CURRENT", "FINAL")
    t = e.last_report_source_sim_ms
    V = {
        k: x.value if x.state == "CURRENT" else x.last.value if x.last else None
        for k, x in R.items()
    }
    for k, x in R.items():
        if k == "eta_ms":
            continue
        no(
            x.state == "NOT_APPLICABLE" or (x.state == "NOT_REPORTED" and k != "latency_ms"),
            f"{k}: not possible",
        )
        no(x.state == "CURRENT" and not now_, "a current value without current reports")
        no(x.state == "UNKNOWN" and now_, "current reports, but a value is missing")
        no(
            x.state == "UNKNOWN" and (x.last is None) != (e.state == "NONE"),
            "last values exist if and only if there were reports",
        )
        no(
            (x.at_sim_ms if x.state == "CURRENT" else x.last.at_sim_ms if x.last else t) != t,
            "a value is not from the last report",
        )
    k = "NO_REPORT_YET"
    gap = None
    if e.state != "NONE":
        no(V["retained_bytes"] > V["package_size_bytes"], "more bytes than the package has")
        no(
            V["received_progress_pct"]
            != received_pct(V["retained_bytes"], V["package_size_bytes"]),
            "received progress does not follow from the bytes",
        )
        no(
            (V["stage"] in FINAL_STAGES) != final or (final and V["stage"] != S.observed_outcome),
            "final stage and outcome belong together",
        )
        no(
            V["stage"] == "DOWNLOADING" and e.download_started_sim_ms is None,
            "a download without a start",
        )
        k = situation(
            "STALE" if quiet else e.state,
            V["stage"],
            V["connected"],
            V["retained_bytes"],
            V["package_size_bytes"],
            V["owner_display_pct"],
        )
        gap = gap_pp(V["retained_bytes"], V["package_size_bytes"], V["owner_display_pct"])
    eta = R["eta_ms"]
    running = now_ and V["stage"] == "DOWNLOADING"
    no(
        eta.last is not None
        or eta.state == "NOT_REPORTED"
        or (eta.state == "NOT_APPLICABLE") != (now_ and not running),
        "remaining time: no history, and only a download has one",
    )
    no(
        eta.state == "CURRENT" and (not V["connected"] or eta.at_sim_ms != t),
        "remaining time without a running download",
    )
    no(
        eta.state == "CURRENT"
        and t - unbroken_since(e.download_started_sim_ms, findings, NOW, gaps)
        < P["throughput_low_window_ms"],
        "a rate or a remaining time without its complete window",
    )
    # 5. findings
    act = [f.code for f in findings if f.status in ("OPEN", "SUSPENDED")]
    no(
        len({f.occurrence_id for f in findings}) != len(findings) or len(set(act)) != len(act),
        "the same finding twice",
    )
    no(any(f.policy_version != policy.version for f in findings), "finding of another policy")
    no(
        any(
            f.status == "OPEN" and (f.present_support == "OPEN_AT_END") != (over and not final)
            for f in findings
        ),
        "without a final report an open finding is not a present one",
    )
    no(
        S.observed_outcome in ("FAILED", "CANCELLED")
        and any(c != "VERIFICATION_FAILED" for c in act),
        "this final report closes every finding of the five rules",
    )
    no(
        quiet and any(f.status == "OPEN" and f.code != "TELEMETRY_STALE" for f in findings),
        "without reports every other finding is suspended",
    )
    no(
        any(f.code == "VERIFICATION_FAILED" for f in findings) and S.observed_outcome != "FAILED",
        "a failed verification needs its final report",
    )
    named = {
        "expected_heartbeat_ms": P["expected_heartbeat_ms"],
        "stale_after_ms": limit,
        "threshold_gt": P["excessive_retries_gt"],
    }
    wide = {
        "EXCESSIVE_RETRIES": P["excessive_retries_window_ms"],
        "NETWORK_THROUGHPUT_LOW": P["throughput_low_window_ms"],
    }
    for f in findings:
        for v in (f.compared_values, *(h.compared_values for h in f.evidence_history)):
            no(
                any(n in v and v[n] != x for n, x in named.items())
                or ("window_ms" in v and v["window_ms"] != wide.get(f.code)),
                "a limit in a finding is not the one of the policy",
            )
    need = {
        "DOWNLOAD_STALLED": P["download_stalled_after_ms"],
        "NETWORK_THROUGHPUT_LOW": P["throughput_low_window_ms"] + P["throughput_low_sustained_ms"],
        "PROGRESS_REPORTING_MISMATCH": P["progress_mismatch_sustained_ms"],
    }
    no(
        any(
            f.code in need
            and (
                e.download_started_sim_ms is None
                or f.detected_sim_ms - e.download_started_sim_ms < need[f.code]
            )
            for f in findings
        ),
        "a finding of the download sooner than its rule allows",
    )
    # 6. present and past answer
    body = diagnosis or (past and past.diagnosis)
    no(
        missing != missing_reason(started, over, e.state, body is not None),
        "the reason for a missing diagnosis",
    )
    no((diagnosis is None) != (missing is not None), "a missing diagnosis needs its reason")
    no(
        (past is not None) != (missing == "RUN_ENDED"),
        "after the end the last answer is history, not the present",
    )
    no(
        (diagnosis is None) != (event_id is None) or (diagnosis is None) != (since is None),
        "event and time of the diagnosis",
    )
    if body is not None:
        grades = [f.evidence_grade for f in findings if f.status == "OPEN"]
        no(
            body.summary == "ABNORMAL_OBSERVATION"
            and body.summary_evidence_grade
            != next(x for x in ("STRONG", "MODERATE", "LIMITED", "INSUFFICIENT") if x in grades)
            if grades
            else False,
            "grade is the best one of the open findings",
        )
        fits(
            body,
            k,
            NOW,
            P,
            e,
            gap,
            unbroken_since(e.download_started_sim_ms, findings, NOW, gaps),
            eta.state == "CURRENT",
        )
        code = {f.occurrence_id: f.code for f in findings if f.status == "OPEN"}
        no(
            {c.occurrence_id for c in body.checks if c.occurrence_id} != set(code),
            "open findings and failed checks differ",
        )
        no(
            any(
                c.occurrence_id
                and code[c.occurrence_id]
                != ("VERIFICATION_FAILED" if c.code == "FINAL_REPORT" else c.code)
                for c in body.checks
            ),
            "a check names the finding of another rule",
        )
        no(
            set(body.suspended) != {f.occurrence_id for f in findings if f.status == "SUSPENDED"},
            "suspended findings differ",
        )
        no(
            eta.state == "CURRENT"
            and body.checks[3].reason_code in ("WINDOW_FILLING", "NO_TRANSFER"),
            "remaining time before the window is complete",
        )


class Snapshot(M):
    """GET /sessions/{id}/diagnostics, every column of a comparison, and stream `state`.

    One database snapshot. ``last_event_id`` is the cursor for the stream.
    """

    session: Session
    evaluated_sim_ms: Ms
    last_event_id: Count
    evidence: Evidence
    readings: Readings
    policy: Policy
    diagnosis: AssessmentBody | None
    diagnosis_missing: Literal["NOT_STARTED", "NOT_RECORDED", "RUN_ENDED"] | None
    diagnosis_event_id: Count | None
    diagnosis_since_sim_ms: Ms | None
    last_diagnosis: Past | None
    findings: tuple[Finding, ...]

    @model_validator(mode="after")
    def _ok(self):
        S = self.session
        if S.last_event_id != self.last_event_id or S.sim_ms != self.evaluated_sim_ms:
            raise ValueError("snapshot mixes two moments")
        if S.policy_hash != self.policy.hash:
            raise ValueError("policy of another session")
        consistent(
            S,
            self.evaluated_sim_ms,
            self.last_event_id,
            self.evidence,
            self.readings,
            self.policy,
            self.diagnosis,
            self.diagnosis_missing,
            self.last_diagnosis,
            self.findings,
            self.diagnosis_event_id,
            self.diagnosis_since_sim_ms,
        )
        return self

    def clock_free(self) -> dict:
        """Everything except what ``clock`` carries.

        The stream may send ``clock`` instead of ``state`` only if this did not change.
        """
        d = self.model_dump(mode="json")
        d.pop("evaluated_sim_ms")
        d["session"].pop("sim_ms")
        d["session"].pop("achieved_speed")
        d["evidence"].pop("age_ms")
        return d


# ------------------------------------------------------------------ history lists and stream
class Sample(M):
    source_sequence: Annotated[StrictInt, Field(ge=1)]
    source_sim_ms: Ms
    delivered_sim_ms: Ms
    heartbeat: StrictBool
    terminal_report: StrictBool
    reported_stage: Stage
    retained_bytes: Count
    package_size_bytes: Annotated[StrictInt, Field(gt=0)]
    displayed_progress_pct: Pct
    throughput_mbps: Dec
    connected: StrictBool
    retries: Count
    latency_ms: Count | None
    storage_available_bytes: Count
    reported_version: Name
    target_version: Name
    failure_code: FailureCode | None

    @model_validator(mode="after")
    def _ok(self):
        if self.delivered_sim_ms < self.source_sim_ms:
            raise ValueError("delivered before measured")
        if self.retained_bytes > self.package_size_bytes:
            raise ValueError("more bytes than the package has")
        if self.terminal_report != (
            self.reported_stage in ("COMPLETED", "FAILED", "CANCELLED")
        ) or (self.failure_code is not None) != (self.reported_stage == "FAILED"):
            raise ValueError("final report, stage and failure code")
        return self


class TelemetryPage(M):
    items: tuple[Sample, ...] = Field(max_length=200)
    next_cursor: str | None
    up_to_sim_ms: Ms

    @model_validator(mode="after")
    def _ok(self):
        q = [x.source_sequence for x in self.items]
        if q != sorted(set(q)) or any(x.delivered_sim_ms > self.up_to_sim_ms for x in self.items):
            raise ValueError("rising numbers, nothing after the bound")
        if any(
            a.source_sim_ms > b.source_sim_ms
            for a, b in zip(self.items, self.items[1:], strict=False)
        ):
            raise ValueError("a later number was measured earlier")
        return self


EventType = Literal[
    "SESSION_CREATED",
    "SESSION_STARTED",
    "SESSION_PAUSED",
    "SESSION_RESUMED",
    "SPEED_CHANGED",
    "RESTART_PAUSED",
    "SESSION_FINISHED",
    "SESSION_CANCELLED",
    "RESOURCE_LIMIT",
    "TELEMETRY_RECEIVED",
    "FINDING_OPENED",
    "FINDING_SUSPENDED",
    "FINDING_RESUMED",
    "FINDING_RECOVERED",
    "FINDING_ENDED_UNRESOLVED",
    "ASSESSMENT_CHANGED",
]


class PCreated(M):
    vehicle_id: UUID
    starting_version: Name
    target_version: Name


class PStarted1(M):
    speed: Speed


class PStarted2(M):
    speed: Speed
    engine_version: Name


class PPaused(M):
    reason: Literal["OPERATOR", "BARRIER"]


class PSpeed(M):
    old_speed: Speed
    new_speed: Speed


class PRestart(M):
    reason: Literal["BACKEND_RESTART", "DATABASE_LOST", "SESSION_ERROR", "STATE_UNREADABLE"]
    previous_state: Literal["RUNNING"]


class PFinished(M):
    observed_outcome: Literal["COMPLETED", "FAILED", "CANCELLED", "UNCONFIRMED"]


class PCancelled(M):
    pass


class PLimit(M):
    resource: Literal["telemetry_samples", "event_rows"]
    limit: Annotated[StrictInt, Field(gt=0)]
    observed_outcome: Literal["COMPLETED", "FAILED", "CANCELLED", "UNCONFIRMED"]


class PTelemetry(M):
    source_sequence: Annotated[StrictInt, Field(ge=1)]
    source_sim_ms: Ms
    delivered_sim_ms: Ms
    reported_stage: Stage
    heartbeat: StrictBool
    terminal_report: StrictBool


class PFinding(M):
    code: FindingCode
    occurrence_id: str
    status_after: Literal["OPEN", "SUSPENDED", "RESOLVED", "ENDED_UNRESOLVED"]
    evidence: EvidenceEntry


PAYLOAD = {
    ("SESSION_CREATED", 1): PCreated,
    ("SESSION_STARTED", 1): PStarted1,
    ("SESSION_STARTED", 2): PStarted2,
    ("SESSION_RESUMED", 1): PStarted1,
    ("SESSION_RESUMED", 2): PStarted2,
    ("SESSION_PAUSED", 1): PPaused,
    ("SPEED_CHANGED", 1): PSpeed,
    ("RESTART_PAUSED", 1): PRestart,
    ("SESSION_FINISHED", 1): PFinished,
    ("SESSION_CANCELLED", 1): PCancelled,
    ("RESOURCE_LIMIT", 1): PLimit,
    ("TELEMETRY_RECEIVED", 1): PTelemetry,
    ("ASSESSMENT_CHANGED", 1): AssessmentBody,
    **{(k, 1): PFinding for k in FINDING_STATUS},
}


class Event(M):
    """The same object in GET /events and in the stream.

    ``event_id`` is the public number: 1, 2, 3 ... without gaps. ``sample`` is the
    delivered report of a TELEMETRY_RECEIVED event.
    """

    session_id: UUID
    event_id: Annotated[StrictInt, Field(ge=1)]
    sim_ms: Ms
    recorded_at: AwareDatetime
    event_type: EventType
    schema_version: Literal[1, 2]
    payload: (
        PCreated
        | PStarted1
        | PStarted2
        | PPaused
        | PSpeed
        | PRestart
        | PFinished
        | PCancelled
        | PLimit
        | PTelemetry
        | PFinding
        | AssessmentBody
    )
    sample: Sample | None

    @model_validator(mode="before")
    @classmethod
    def _typed(cls, d):
        """the event type decides which model the payload must have; nothing else is tried"""
        if isinstance(d, dict) and isinstance(d.get("payload"), dict):
            t = PAYLOAD.get((d.get("event_type"), d.get("schema_version")))
            if t is None:
                raise ValueError("no public payload for this type and version")
            return {**d, "payload": t.model_validate(d["payload"])}
        return d

    @model_validator(mode="after")
    def _ok(self):
        p, x = self.payload, self.sample
        if type(p) is not PAYLOAD.get((self.event_type, self.schema_version)):
            raise ValueError("payload of another event type")
        if (self.event_type == "TELEMETRY_RECEIVED") != (x is not None):
            raise ValueError("sample belongs to TELEMETRY_RECEIVED")
        if x is not None:
            if any(getattr(p, k) != getattr(x, k) for k in PTelemetry.model_fields):
                raise ValueError("payload and sample disagree")
            if x.delivered_sim_ms != self.sim_ms:
                raise ValueError("time of the event is the time of delivery")
        if isinstance(p, PFinding) and (
            p.status_after != FINDING_STATUS[self.event_type]
            or p.evidence.phase != self.event_type
            or p.evidence.sim_ms != self.sim_ms
        ):
            raise ValueError("finding event: status, phase or time")
        if isinstance(p, PFinding):
            compared_ok(p.evidence.compared_values, self.sim_ms)
            if p.code == "VERIFICATION_FAILED" and self.event_type != "FINDING_OPENED":
                raise ValueError("a failed verification is never closed")
        if isinstance(p, AssessmentBody):
            for c in p.checks:
                if (
                    c.window_start_sim_ms is not None
                    and not 0 <= self.sim_ms - c.window_start_sim_ms < c.required_ms + 15_000
                ):
                    raise ValueError(
                        "window from the future, or full for longer than a silence can hold it open"
                    )
        if (self.event_type == "SESSION_CREATED") != (self.event_id == 1):
            raise ValueError("event 1 is the creation of the session")
        if self.event_type in ("SESSION_CREATED", "SESSION_STARTED") and self.sim_ms != 0:
            raise ValueError("created and started at second 0")
        if isinstance(p, PSpeed) and p.old_speed == p.new_speed:
            raise ValueError("no change")
        return self


class EventPage(M):
    items: tuple[Event, ...] = Field(max_length=200)
    next_cursor: str | None
    up_to_event_id: Count

    @model_validator(mode="after")
    def _ok(self):
        n = [e.event_id for e in self.items]
        if n and (
            n != list(range(n[0], n[0] + len(n)))
            or n[-1] > self.up_to_event_id
            or len({e.session_id for e in self.items}) != 1
        ):
            raise ValueError("a page holds consecutive events of one session up to its bound")
        if any(a.sim_ms > b.sim_ms for a, b in zip(self.items, self.items[1:], strict=False)):
            raise ValueError("time runs backwards")
        if ((n[-1] if n else 0) < self.up_to_event_id and (self.next_cursor is None or not n)) or (
            n and n[-1] == self.up_to_event_id and self.next_cursor is not None
        ):
            raise ValueError("the cursor is missing before the bound, or present at the bound")
        return self


class Clock(M):
    """Stream message ``clock``, no id.

    Sent only if the snapshot of this moment differs from the last ``state`` in
    nothing but these values. Never evidence.
    """

    session_id: UUID
    sim_ms: Ms
    last_event_id: Count
    age_ms: Ms | None
    achieved_speed: float | None

    @model_validator(mode="after")
    def _ok(self):
        if self.age_ms is not None and self.age_ms > self.sim_ms:
            raise ValueError("older than the session")
        return self


class Keepalive(M):
    server_time_at: AwareDatetime


class Resync(M):
    reason: Literal["CURSOR_AHEAD"]
    last_event_id: Count


class End(M):
    runner_state: Literal["FINISHED", "CANCELLED"]
    last_event_id: Count


# ------------------------------------------------------------------ comparison, report, truth
class Barrier(M):
    """Only if every requested session belongs to the same bundle.

    ``all_at_barrier`` speaks about the requested ones.
    """

    comparison_id: UUID
    barrier_sim_ms: Ms
    sessions_in_bundle: Literal[3]
    all_at_barrier: bool


class Comparison(M):
    items: tuple[Snapshot, ...] = Field(min_length=2, max_length=3)
    read_at: AwareDatetime
    same_virtual_time: bool
    barrier: Barrier | None
    notices: tuple[
        Literal[
            "DIFFERENT_VIRTUAL_TIMES",
            "DIFFERENT_POLICIES",
            "DIFFERENT_PACKAGE_SIZES",
            "PACKAGE_SIZE_UNKNOWN",
            "NOT_ALL_STARTED",
        ],
        ...,
    ]

    @model_validator(mode="after")
    def _ok(self):
        if len({i.session.id for i in self.items}) != len(self.items):
            raise ValueError("the same session twice")
        same = len({i.evaluated_sim_ms for i in self.items}) == 1
        if same != self.same_virtual_time or same == ("DIFFERENT_VIRTUAL_TIMES" in self.notices):
            raise ValueError("virtual times")
        size = [
            x.value if x.state == "CURRENT" else x.last.value if x.last else None
            for x in (i.readings.package_size_bytes for i in self.items)
        ]
        known = {z for z in size if z is not None}
        if (len(known) > 1) != ("DIFFERENT_PACKAGE_SIZES" in self.notices):
            raise ValueError("package sizes")
        if (None in size) != ("PACKAGE_SIZE_UNKNOWN" in self.notices):
            raise ValueError("unknown package size")
        if len(set(self.notices)) != len(self.notices):
            raise ValueError("notice twice")
        if any(i.session.runner_state == "CREATED" for i in self.items) != (
            "NOT_ALL_STARTED" in self.notices
        ):
            raise ValueError("not all started")
        if self.barrier and self.barrier.all_at_barrier != all(
            i.evaluated_sim_ms == self.barrier.barrier_sim_ms
            and i.session.runner_state == "OPERATOR_PAUSED"
            and i.session.pause_reason == "BARRIER"
            for i in self.items
        ):
            raise ValueError("barrier")
        if (len({i.policy.hash for i in self.items}) > 1) != ("DIFFERENT_POLICIES" in self.notices):
            raise ValueError("policies")
        return self


class BundleIn(M):
    target_version: Name = "SYN-1.5.0"
    speed: Speed = 60

    @field_validator("speed", mode="before")
    @classmethod
    def refuse_truth_values_and_fractions(cls, value: object) -> object:
        """``true`` equals 1 in Python; as a speed it is as wrong as in POST /sessions."""

        if isinstance(value, (bool, float)):
            raise ValueError("unsupported playback speed")
        return value


class BundleOut(M):
    """No label, no scenario, no order of the cases.

    The technician learns the cases from the reports only (DEM-09, ISO-04).
    """

    comparison_id: UUID
    session_ids: tuple[UUID, UUID, UUID]
    barrier_sim_ms: Ms
    created_at: AwareDatetime


class TimelineEntry(M):
    event_id: Count
    sim_ms: Ms
    recorded_at: AwareDatetime
    kind: EventType | Literal["REPORTED_STAGE"]
    text: Text
    occurrence_id: str | None

    @model_validator(mode="after")
    def _ok(self):
        if self.kind.startswith("FINDING_") != (self.occurrence_id is not None):
            raise ValueError("a finding belongs to entries about findings, and only to them")
        return self


class Gap(M):
    """time without a heartbeat between two heartbeats; to = null: still open at the cutoff"""

    from_source_sim_ms: Ms
    to_source_sim_ms: Ms | None
    duration_ms: Ms


class ReportSession(M):
    """No speed and no achieved speed: they are facts of this computer, not of the evidence."""

    id: UUID
    vehicle_id: UUID
    synthetic_code: Name
    vehicle_profile: Name
    starting_version: Name
    target_version: Name
    runner_state: RunnerState
    observed_outcome: Outcome
    engine_version: str
    created_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None


class AtBarrier(M):
    """what was known at the barrier; made only from reports and events before the pause"""

    barrier_sim_ms: Ms
    event_id: Count
    last_report: Sample | None
    report_age_ms: Ms | None
    diagnosis: AssessmentBody | None


class ReportContent(M):
    report_version: Literal[1]
    data_label: Literal["SYNTHETIC"]
    notice: Text
    session: ReportSession
    cutoff_event_id: Count
    cutoff_sim_ms: Ms
    evidence: Evidence
    readings: Readings
    policy: Policy
    at_barrier: AtBarrier | None
    diagnosis: AssessmentBody | None
    diagnosis_missing: Literal["NOT_STARTED", "NOT_RECORDED", "RUN_ENDED"] | None
    diagnosis_event_id: Count | None
    diagnosis_since_sim_ms: Ms | None
    last_diagnosis: Past | None
    findings: tuple[Finding, ...]
    reports_received: Count
    timeline: tuple[TimelineEntry, ...] = Field(min_length=1)
    samples: tuple[Sample, ...]
    gaps: tuple[Gap, ...]
    limitations: tuple[Text, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _ok(self):
        S, NOW, H, e, P = (
            self.session,
            self.cutoff_sim_ms,
            self.cutoff_event_id,
            self.evidence,
            self.policy.parameters,
        )

        def no(x, t):
            if x:
                raise ValueError(t)

        consistent(
            S,
            NOW,
            H,
            e,
            self.readings,
            self.policy,
            self.diagnosis,
            self.diagnosis_missing,
            self.last_diagnosis,
            self.findings,
            self.diagnosis_event_id,
            self.diagnosis_since_sim_ms,
            self.gaps,
        )
        # The timeline is complete: public numbers have no gaps. Every number is an
        # entry or a received report.
        T = self.timeline
        own = [t for t in T if t.kind != "REPORTED_STAGE"]
        ids = [t.event_id for t in T]
        no(
            ids != sorted(set(ids))
            or ids[-1] > H
            or any(a.sim_ms > b.sim_ms for a, b in itertools.pairwise(T))
            or T[-1].sim_ms > NOW,
            "timeline: rising numbers and times, up to the cutoff",
        )
        no(
            T[0].kind != "SESSION_CREATED" or T[0].event_id != 1 or T[0].sim_ms != 0,
            "timeline begins with the creation",
        )
        no(
            any(t.kind == "TELEMETRY_RECEIVED" for t in T) or len(own) + self.reports_received != H,
            "timeline: an event is missing or there is one too many",
        )
        no(
            (self.reports_received == 0) != (e.state == "NONE")
            or len(T) - len(own) > self.reports_received,
            "number of reports",
        )
        life = {
            "SESSION_CREATED": "CREATED",
            "SESSION_STARTED": "RUNNING",
            "SESSION_RESUMED": "RUNNING",
            "SESSION_PAUSED": "OPERATOR_PAUSED",
            "RESTART_PAUSED": "RESTART_PAUSED",
            "SESSION_FINISHED": "FINISHED",
            "RESOURCE_LIMIT": "FINISHED",
            "SESSION_CANCELLED": "CANCELLED",
        }
        no(
            [life[t.kind] for t in own if t.kind in life][-1] != S.runner_state,
            "state of the simulation against the timeline",
        )
        no(
            S.runner_state != "RUNNING" and (own[-1].event_id != H or own[-1].sim_ms != NOW),
            "a simulation that stands still ends with the event that stopped it, "
            "or a command after it",
        )
        ends = [
            t for t in own if t.kind in ("SESSION_FINISHED", "SESSION_CANCELLED", "RESOURCE_LIMIT")
        ]
        over = S.runner_state in ("FINISHED", "CANCELLED")
        no(
            len(ends) != over
            or (
                over
                and (
                    ends[0].event_id != H
                    or (ends[0].kind == "SESSION_CANCELLED") != (S.runner_state == "CANCELLED")
                )
            ),
            "end of the simulation in the timeline",
        )
        no(
            sorted(
                (t.kind, t.sim_ms, t.occurrence_id) for t in own if t.kind.startswith("FINDING_")
            )
            != sorted(
                (h.phase, h.sim_ms, f.occurrence_id)
                for f in self.findings
                for h in f.evidence_history
            ),
            "timeline and findings tell different stories",
        )
        said = [(t.event_id, t.sim_ms) for t in own if t.kind == "ASSESSMENT_CHANGED"]
        now_ = (
            (self.diagnosis_event_id, self.diagnosis_since_sim_ms)
            if self.diagnosis
            else (self.last_diagnosis.event_id, self.last_diagnosis.since_sim_ms)
            if self.last_diagnosis
            else None
        )
        no(
            (said[-1] if said else None) != now_,
            "the last assessment of the timeline is the one that is shown",
        )
        # reports: each one that is referred to, and the last one
        X = self.samples
        q = [x.source_sequence for x in X]
        need = {
            n
            for f in self.findings
            for n in (*f.sample_refs, *(z for h in f.evidence_history for z in h.sample_refs))
        }
        no(
            q != sorted(set(q))
            or len(q) > self.reports_received
            or any(x.delivered_sim_ms > NOW for x in X),
            "reports: once, in order, before the cutoff",
        )
        no(not need <= set(q), "a finding refers to a report that is not included")
        if e.state != "NONE":
            no(
                not X
                or X[-1].source_sim_ms != e.last_report_source_sim_ms
                or X[-1].delivered_sim_ms != e.last_report_delivered_sim_ms,
                "the last report is missing",
            )

            def val(k):
                return (lambda x: x.value if x.state == "CURRENT" else x.last.value)(
                    getattr(self.readings, k)
                )

            no(
                (
                    X[-1].reported_stage,
                    X[-1].retained_bytes,
                    X[-1].package_size_bytes,
                    X[-1].displayed_progress_pct,
                    X[-1].connected,
                    X[-1].retries,
                    X[-1].throughput_mbps,
                    X[-1].storage_available_bytes,
                    X[-1].reported_version,
                    X[-1].latency_ms,
                )
                != (
                    *(
                        val(k)
                        for k in (
                            "stage",
                            "retained_bytes",
                            "package_size_bytes",
                            "owner_display_pct",
                            "connected",
                            "retries",
                            "throughput_mbps",
                            "storage_available_bytes",
                            "reported_version",
                        )
                    ),
                    None if self.readings.latency_ms.state == "NOT_REPORTED" else val("latency_ms"),
                ),
                "readings are not those of the last report",
            )
        # silence
        quiet = (
            any(f.code == "TELEMETRY_STALE" and f.status == "OPEN" for f in self.findings)
            and e.state != "NONE"
        )
        G = self.gaps
        no(
            any(
                g.duration_ms
                != (NOW if g.to_source_sim_ms is None else g.to_source_sim_ms)
                - g.from_source_sim_ms
                or g.duration_ms <= P["expected_heartbeat_ms"]
                for g in G
            ),
            "gap: duration",
        )
        no(
            any(
                a.to_source_sim_ms is None or a.to_source_sim_ms > b.from_source_sim_ms
                for a, b in itertools.pairwise(G)
            ),
            "gaps: in order",
        )
        no(
            (bool(G) and G[-1].to_source_sim_ms is None) != quiet
            or (quiet and G[-1].duration_ms != e.age_ms),
            "an open gap belongs to an open silence",
        )
        # the barrier
        B = self.at_barrier
        stops = {(t.event_id, t.sim_ms) for t in own if t.kind == "SESSION_PAUSED"}
        if B:
            no(
                (B.event_id, B.barrier_sim_ms) not in stops,
                "the barrier is a pause of the timeline",
            )
            no(
                (B.last_report is None) != (B.report_age_ms is None)
                or (
                    B.last_report is not None
                    and (
                        B.last_report.delivered_sim_ms > B.barrier_sim_ms
                        or B.report_age_ms != B.barrier_sim_ms - B.last_report.source_sim_ms
                    )
                ),
                "barrier: last report and its age",
            )
            no(
                B.last_report is not None and B.last_report not in X,
                "barrier: its last report is one of the reports",
            )
            no(
                B.last_report is not None
                and any(
                    B.last_report.source_sequence < x.source_sequence
                    and x.delivered_sim_ms <= B.barrier_sim_ms
                    for x in X
                ),
                "barrier: there was a later report",
            )
            before = [t for t in own if t.kind == "ASSESSMENT_CHANGED" and t.event_id < B.event_id]
            no((B.diagnosis is None) != (not before), "barrier: assessment")
            if B.diagnosis:  # the same rules as for the present, at the second of the barrier
                last_report, T0 = B.last_report, B.barrier_sim_ms
                then = {
                    f.occurrence_id: (
                        f.code,
                        FINDING_STATUS[[h.phase for h in f.evidence_history if h.sim_ms <= T0][-1]],
                    )
                    for f in self.findings
                    if f.detected_sim_ms <= T0
                }
                open_ = {o: c for o, (c, st) in then.items() if st == "OPEN"}
                silent = "TELEMETRY_STALE" in open_.values()
                limit = P["expected_heartbeat_ms"] * P["telemetry_stale_after_heartbeats"]
                no(
                    {c.occurrence_id: c.code for c in B.diagnosis.checks if c.occurrence_id}
                    != open_,
                    "barrier: open findings and failed checks differ",
                )
                no(
                    set(B.diagnosis.suspended)
                    != {o for o, (c, st) in then.items() if st == "SUSPENDED"},
                    "barrier: suspended findings differ",
                )
                no(
                    last_report is not None and not silent and B.report_age_ms >= limit,
                    "barrier: reports too old to be current",
                )
                no(
                    last_report is not None and last_report.terminal_report,
                    "barrier: nobody is stopped after a final report",
                )
                k = (
                    "NO_REPORT_YET"
                    if last_report is None
                    else situation(
                        "STALE" if silent else "CURRENT",
                        last_report.reported_stage,
                        last_report.connected,
                        last_report.retained_bytes,
                        last_report.package_size_bytes,
                        last_report.displayed_progress_pct,
                    )
                )
                start = (
                    e.download_started_sim_ms
                    if last_report is not None
                    and e.download_started_sim_ms is not None
                    and e.download_started_sim_ms <= last_report.source_sim_ms
                    else None
                )
                fits(
                    B.diagnosis,
                    k,
                    T0,
                    P,
                    SimpleNamespace(
                        last_report_source_sim_ms=last_report and last_report.source_sim_ms,
                        last_report_delivered_sim_ms=last_report and last_report.delivered_sim_ms,
                        download_started_sim_ms=start,
                    ),
                    None
                    if last_report is None
                    else gap_pp(
                        last_report.retained_bytes,
                        last_report.package_size_bytes,
                        last_report.displayed_progress_pct,
                    ),
                    unbroken_since(start, self.findings, T0, G),
                )
        return self


class Report(M):
    generated_at: AwareDatetime
    software_version: str
    content_sha256: Hash
    content: ReportContent

    @model_validator(mode="after")
    def _ok(self):
        if self.content_sha256 != digest(self.content.model_dump(mode="json")):
            raise ValueError("hash does not belong to the content")
        return self


def digest(content: dict) -> str:
    import hashlib
    import json

    return hashlib.sha256(
        json.dumps(
            content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


class GroundTruth(M):
    session_id: UUID
    scenario_slug: str
    scenario_title: str
    seed: Count
    config: dict[str, Any]
    internal_outcome: Outcome
    failure_reason: str | None
    installed_version: Name
    transitions: tuple[dict[str, Any], ...]


class Problem(M):
    code: Literal[
        "NOT_FOUND",
        "VALIDATION_ERROR",
        "CONFLICT",
        "LIMIT_EXCEEDED",
        "PAYLOAD_TOO_LARGE",
        "REQUEST_TIMEOUT",
        "FORBIDDEN",
        "METHOD_NOT_ALLOWED",
        "DATABASE_UNAVAILABLE",
        "SCHEMA_MISMATCH",
        "DEFAULT_POLICY_MISSING",
        "INTERNAL_ERROR",
    ]
    message: Text
    request_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]{8,64}$")]
    details: dict[str, Any]


# The technician-facing answers by their public name. The device protocol is not part of
# this product module, so ``device-message`` is intentionally absent.
PUBLISHED = {
    "assessment-changed": AssessmentBody,
    "finding": Finding,
    "snapshot": Snapshot,
    "telemetry-page": TelemetryPage,
    "event": Event,
    "event-page": EventPage,
    "stream-state": Snapshot,
    "stream-clock": Clock,
    "stream-keepalive": Keepalive,
    "stream-resync": Resync,
    "stream-end": End,
    "comparison": Comparison,
    "bundle-request": BundleIn,
    "bundle": BundleOut,
    "report": Report,
    "ground-truth": GroundTruth,
    "problem": Problem,
}
