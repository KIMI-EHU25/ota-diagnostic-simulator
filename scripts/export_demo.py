"""Export the recorded three-vehicle comparison from real engine runs.

    uv run --frozen python scripts/export_demo.py
    uv run --frozen python scripts/export_demo.py --check

Three core configurations run through the real headless composition: an actual transfer stall,
a stale progress display and missing telemetry. Only observed values leave the engine: the
delivered reports, the diagnostic result at every five seconds and the diagnostic events. No
scenario name, label, seed, configuration, fault, true state, runner metadata or wall-clock
value is written.

Output: ``frontend/public/recording/part-1.json`` holds t = 0..600 s and
``frontend/public/recording/part-2.json`` holds t = 605 s to the end plus the observed outcome.
The split means a playback page that stops at 600 s has not asked for anything that follows it;
the next part is fetched by convention (``part-<n+1>.json``) only after playback passes the end
of the loaded part. Part 1 carries no pointer to part 2, no outcome and no total length.

``--check`` regenerates both files in memory and compares them byte for byte with the committed
files. The output is deterministic: no timestamp, randomness, hostname or platform data is
included, so a second run and a run on another platform write the same bytes.

Times are relative to the first delivered DOWNLOADING report (``t0_sim_ms``, simulation second
40): ``sim_ms = t0_sim_ms + t * 1000``. Engine ``*_sim_ms`` fields stay absolute simulation
milliseconds. Decimal-valued engine quantities are JSON strings exactly as the engine
serializes them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from ota_sim import ENGINE_VERSION
from ota_sim.composition.headless import HeadlessResult, HeadlessRunner, ObservedOutcome
from ota_sim.diagnostics.contracts import (
    DiagnosticEvent,
    DiagnosticEventType,
    DiagnosticResult,
    EvidenceGrade,
    Finding,
    FindingClassification,
    FindingStatus,
    Resolution,
    Severity,
    SummaryCode,
)
from ota_sim.diagnostics.engine import DiagnosticEngine
from ota_sim.diagnostics.policy import load_default_policy
from ota_sim.observation.contracts import ObservedSnapshot, OtaStage, ReportableFailureCode
from ota_sim.simulation.config import SimulationConfig
from ota_sim.simulation.scenarios import core_config

ROOT = Path(__file__).resolve().parents[1]
RECORDING_DIR = ROOT / "frontend" / "public" / "recording"
FORMAT = "ota-recording/2"
STEP_MS = 5000
STEP_SECONDS = STEP_MS // 1000
SPLIT_T = 600
VEHICLE_COUNT = 3
FIRST_VEHICLE_NUMBER = 101
MAX_TOTAL_BYTES = 1_000_000
# The three configurations whose observed output is recorded. Their names, and every other
# private simulator input, stay in this file: the recording contains no case identity.
CASES = ("actual_stall", "stale_display", "missing_telemetry")
# Vehicles are ordered by a digest of their delivered-report stream, not by case name or by
# the order the configurations were supplied. The salt makes the order a fixed, reproducible
# content order rather than one derived from the case list. Codes carry only that position.
_NEUTRAL_ORDER_SALT = b"ota-recording/order/1\n"

# Only these technician-view fields cross from a report into the recording. ``synthetic_code``
# replaces the simulator's private vehicle identifier; the profile is part of the vehicle row.
_REPORT_FIELDS = (
    "source_sequence",
    "source_sim_ms",
    "delivered_sim_ms",
    "heartbeat",
    "terminal_report",
    "reported_stage",
    "retained_bytes",
    "package_size_bytes",
    "displayed_progress_pct",
    "throughput_mbps",
    "connected",
    "retries",
    "latency_ms",
    "storage_available_bytes",
    "reported_version",
    "target_version",
    "failure_code",
)
_TERMINAL_OUTCOMES = {
    OtaStage.COMPLETED: "COMPLETED",
    OtaStage.FAILED: "FAILED",
    OtaStage.CANCELLED: "CANCELLED",
}

_CHECK_CODES = (
    "TELEMETRY_STALE",
    "EXCESSIVE_RETRIES",
    "DOWNLOAD_STALLED",
    "NETWORK_THROUGHPUT_LOW",
    "PROGRESS_REPORTING_MISMATCH",
)
_ASSESSMENT_CODES = ("ABNORMAL", "NORMAL_SUPPORTED", "OBSERVING", "UNKNOWN")
_CHECK_RESULTS = (
    "PASSED",
    "PENDING",
    "FAILED",
    "NOT_COMPLETED",
    "UNAVAILABLE",
    "NOT_APPLICABLE",
    "NO_MONITOR",
)
_CHECK_REASONS = (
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
)


# --------------------------------------------------------------------------- strict models
# The allowlist is enforced by validation: every model forbids unknown keys and declares only
# fields that are observed data or recording framing. Prose is an integer index into ``texts``.


class _StrictModel(BaseModel):
    """A model that refuses unknown keys, coerces nothing and never mutates."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class VehicleRecord(_StrictModel):
    synthetic_code: str
    profile: str
    starting_version: str
    target_version: str
    package_size_bytes: StrictInt = Field(gt=0)


class FindingDefinition(_StrictModel):
    """The fields of a finding that do not change once it is detected."""

    occurrence_id: str
    synthetic_code: str
    code: str
    scope: str
    classification: FindingClassification
    severity: Severity
    evidence_grade: EvidenceGrade
    first_seen_sim_ms: StrictInt = Field(ge=0)
    detected_sim_ms: StrictInt = Field(ge=0)
    threshold: StrictInt = Field(ge=0)
    suggested_next_check: StrictInt = Field(ge=0)
    uncertainty: StrictInt = Field(ge=0)


class FindingValues(_StrictModel):
    """The values of one finding at one five-second step."""

    finding: StrictInt = Field(ge=0)
    status: FindingStatus
    status_reason: StrictInt | None = Field(default=None, ge=0)
    last_seen_sim_ms: StrictInt = Field(ge=0)
    resolved_sim_ms: StrictInt | None = Field(default=None, ge=0)
    resolution: Resolution | None = None
    sample_refs: list[StrictInt]
    compared_values: dict[str, str | StrictInt | StrictBool | None]


AssessmentCode = Literal["ABNORMAL", "NORMAL_SUPPORTED", "OBSERVING", "UNKNOWN"]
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
CheckReasonCode = Literal[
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


class CheckRecord(_StrictModel):
    """One engine check; ``reason`` is an index into the shared text table."""

    code: CheckCode
    result: CheckResult
    reason_code: CheckReasonCode
    reason: StrictInt = Field(ge=0)
    window_start_sim_ms: StrictInt | None = Field(default=None, ge=0)
    required_ms: StrictInt | None = Field(default=None, ge=0)
    occurrence_id: str | None = None

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        if (self.window_start_sim_ms is None) != (self.required_ms is None):
            raise ValueError("a window has both a start and a required time")
        return self


class StepResult(_StrictModel):
    """The engine's diagnostic result for one vehicle at one step."""

    summary: SummaryCode
    summary_detail: StrictInt = Field(ge=0)
    summary_evidence_grade: EvidenceGrade
    fresh_valid_samples: StrictInt = Field(ge=0)
    findings: list[FindingValues]
    assessment: AssessmentCode
    checks: list[CheckRecord] = Field(min_length=5, max_length=6)
    suspended: list[str]


class StepRecord(_StrictModel):
    t: StrictInt = Field(ge=0)
    sim_ms: StrictInt = Field(ge=0)
    results: list[StepResult] = Field(min_length=VEHICLE_COUNT, max_length=VEHICLE_COUNT)


class DeliveredReport(_StrictModel):
    """A technician.telemetry_samples row, linked to its synthetic vehicle code."""

    synthetic_code: str
    source_sequence: StrictInt = Field(ge=1)
    source_sim_ms: StrictInt = Field(ge=0)
    delivered_sim_ms: StrictInt = Field(ge=0)
    heartbeat: StrictBool
    terminal_report: StrictBool
    reported_stage: OtaStage
    retained_bytes: StrictInt = Field(ge=0)
    package_size_bytes: StrictInt = Field(gt=0)
    displayed_progress_pct: str
    throughput_mbps: str
    connected: StrictBool
    retries: StrictInt = Field(ge=0)
    latency_ms: StrictInt | None = Field(default=None, ge=0)
    storage_available_bytes: StrictInt = Field(ge=0)
    reported_version: str
    target_version: str
    failure_code: ReportableFailureCode | None = None


class EvidenceRecord(_StrictModel):
    phase: DiagnosticEventType
    sim_ms: StrictInt = Field(ge=0)
    sample_refs: list[StrictInt]
    compared_values: dict[str, str | StrictInt | StrictBool | None]
    threshold: StrictInt = Field(ge=0)
    reason: str | None = None


class EventRecord(_StrictModel):
    event_index: StrictInt = Field(ge=0)
    event_type: DiagnosticEventType
    sim_ms: StrictInt = Field(ge=0)
    code: str
    occurrence_id: str
    status_after: FindingStatus
    evidence: EvidenceRecord


class ObservedEnd(_StrictModel):
    t: StrictInt = Field(ge=0)
    sim_ms: StrictInt = Field(ge=0)
    observed_outcome: dict[str, ObservedOutcome]


class RecordingPart(_StrictModel):
    """One lazily loaded part of the recording; unknown keys are refused."""

    format: Literal["ota-recording/2"]
    part: Literal[1, 2]
    from_t: StrictInt = Field(ge=0)
    to_t: StrictInt = Field(ge=0)
    step_ms: Literal[5000]
    t0_sim_ms: StrictInt = Field(ge=0)
    engine_version: str
    policy_version: str
    policy_hash: str
    vehicles: list[VehicleRecord] = Field(min_length=VEHICLE_COUNT, max_length=VEHICLE_COUNT)
    texts: list[str]
    findings: list[FindingDefinition]
    reports: list[DeliveredReport]
    steps: list[StepRecord]
    events: list[EventRecord]
    end: ObservedEnd | None = None

    @model_validator(mode="after")
    def validate_part(self) -> Self:
        if self.step_ms != STEP_MS:
            raise ValueError("step_ms must be 5000")
        if not self.steps:
            raise ValueError("a part needs at least one step")
        first, last = self.steps[0], self.steps[-1]
        if first.t != self.from_t or last.t != self.to_t:
            raise ValueError("steps must span from_t to to_t inclusive")
        previous = self.from_t - STEP_SECONDS
        for step in self.steps:
            if step.t != previous + STEP_SECONDS:
                raise ValueError("steps must be consecutive multiples of five seconds")
            if step.sim_ms != self.t0_sim_ms + step.t * 1000:
                raise ValueError("step sim_ms must equal t0_sim_ms + t * 1000")
            previous = step.t
        for report in self.reports:
            if report.delivered_sim_ms > self.t0_sim_ms + self.to_t * 1000:
                raise ValueError("a part cannot contain a report delivered after its last step")
        for event in self.events:
            if event.sim_ms > self.t0_sim_ms + self.to_t * 1000:
                raise ValueError("a part cannot contain an event after its last step")
        for step in self.steps:
            for result in step.results:
                codes = tuple(check.code for check in result.checks)
                if codes[:5] != _CHECK_CODES:
                    raise ValueError("the five rules must come first, in the fixed order")
                if len(codes) == 6 and codes[5] not in ("FINAL_REPORT", "COVERAGE"):
                    raise ValueError("the sixth check can only be FINAL_REPORT or COVERAGE")
                for check in result.checks:
                    if (check.window_start_sim_ms is None) != (check.required_ms is None):
                        raise ValueError("a check window has both a start and a required time")
        if self.part == 1 and self.end is not None:
            raise ValueError("only the last part may carry the observed end")
        if self.part == 2:
            if self.end is None:
                raise ValueError("the second part must carry the observed end")
            if self.end.t != self.to_t:
                raise ValueError("the observed end must be the last step")
            if self.end.sim_ms != self.t0_sim_ms + self.end.t * 1000:
                raise ValueError("the observed end must use the step timestamp")
            if set(self.end.observed_outcome) != {
                vehicle.synthetic_code for vehicle in self.vehicles
            }:
                raise ValueError("the observed outcome must cover exactly the recorded vehicles")
        return self


# --------------------------------------------------------------------------------- helpers


class _TextTable:
    """A first-use ordered text table shared by both parts.

    Part 1 owns the entries registered while it is built; part 2 appends only texts that part 1
    did not use. A part 2 index therefore refers to ``part1.texts ++ part2.texts``.
    """

    def __init__(self) -> None:
        self._index: dict[str, int] = {}
        self._values: list[str] = []

    def add(self, text: str) -> int:
        existing = self._index.get(text)
        if existing is not None:
            return existing
        index = len(self._values)
        self._index[text] = index
        self._values.append(text)
        return index

    def values(self) -> list[str]:
        return list(self._values)


@dataclass(frozen=True)
class _Run:
    """One configured case: its full engine result, its five-second steps and its identity."""

    config: SimulationConfig
    outcome: HeadlessResult
    observations: tuple[ObservedSnapshot, ...]
    steps: tuple[DiagnosticResult, ...]
    t0_sim_ms: int
    digest: str
    observed_outcome: str


def _first_downloading_sim_ms(observations: Sequence[ObservedSnapshot]) -> int:
    downloading = [obs for obs in observations if obs.reported_stage is OtaStage.DOWNLOADING]
    if not downloading:
        raise RuntimeError("a run delivered no DOWNLOADING report")
    first = min(downloading, key=lambda obs: (obs.delivered_sim_ms, obs.source_sequence))
    if first.delivered_sim_ms != first.source_sim_ms:
        raise RuntimeError("the first DOWNLOADING report was delayed; t0 is ambiguous")
    return first.source_sim_ms


def _neutral_digest(observations: Sequence[ObservedSnapshot]) -> str:
    """Hash the observed report stream only; never a config field or a case name."""

    rows = []
    for observed in observations:
        row = observed.model_dump(mode="json")
        row.pop("vehicle_id")
        rows.append(row)
    payload = _NEUTRAL_ORDER_SALT + json.dumps(
        rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _derived_outcome(observations: Sequence[ObservedSnapshot], end_sim_ms: int) -> str:
    """Observed outcome only: a delivered terminal report, or no confirmation by the end."""

    terminal = [
        obs for obs in observations if obs.terminal_report and obs.delivered_sim_ms <= end_sim_ms
    ]
    if not terminal:
        return "UNCONFIRMED"
    last = max(terminal, key=lambda obs: (obs.delivered_sim_ms, obs.source_sequence))
    return _TERMINAL_OUTCOMES[last.reported_stage]


def _capture(configs: Sequence[SimulationConfig]) -> tuple[list[_Run], int, int, int]:
    """Run every config, derive the shared timeline and evaluate every five-second step."""

    if len(configs) != VEHICLE_COUNT:
        raise ValueError(f"the recording needs exactly {VEHICLE_COUNT} configurations")
    captured: list[tuple[SimulationConfig, HeadlessResult, tuple[ObservedSnapshot, ...], int]] = []
    for config in configs:
        outcome = HeadlessRunner(config, policy=load_default_policy()).run()
        observations = outcome.observations
        captured.append((config, outcome, observations, _first_downloading_sim_ms(observations)))

    t0_values = {t0 for _, _, _, t0 in captured}
    if len(t0_values) != 1:
        raise RuntimeError("the recorded vehicles do not share the first DOWNLOADING report time")
    t0 = t0_values.pop()

    terminal_sims = sorted(
        obs.source_sim_ms
        for _, _, observations, _ in captured
        for obs in observations
        if obs.terminal_report
    )
    if not terminal_sims:
        raise RuntimeError("no vehicle delivered a terminal report; there is no observed end")
    end_sim_ms = terminal_sims[-1]
    offset = end_sim_ms - t0
    if offset % STEP_MS:
        raise RuntimeError("the observed end is not on the five-second step grid")
    end_t = offset // 1000
    t_values = list(range(0, end_t + 1, STEP_SECONDS))
    if t_values[-1] != end_t:
        raise RuntimeError("the observed end is not on the five-second step grid")
    for _, _, observations, _ in captured:
        if any(obs.delivered_sim_ms > end_sim_ms for obs in observations):
            raise RuntimeError("a report was delivered after the observed end")

    runs: list[_Run] = []
    for config, outcome, observations, _ in captured:
        engine = DiagnosticEngine(outcome.policy)
        steps = tuple(engine.evaluate(observations, t0 + t * 1000) for t in t_values)
        # At the run's own final evaluation time the five-second view must equal the runner's
        # final result; after an earlier terminal report the engine result stays consistent.
        final_offset = outcome.final_state.sim_ms - t0
        if final_offset >= 0 and final_offset % 1000 == 0:
            final_t = final_offset // 1000
            if final_t in t_values and steps[t_values.index(final_t)] != outcome.diagnostics:
                raise RuntimeError("the recorded steps disagree with the headless final result")
        observed_outcome = _derived_outcome(observations, end_sim_ms)
        if observed_outcome != outcome.observed_outcome:
            raise RuntimeError("the observed outcome disagrees with the headless observation")
        runs.append(
            _Run(
                config=config,
                outcome=outcome,
                observations=tuple(observations),
                steps=steps,
                t0_sim_ms=t0,
                digest=_neutral_digest(observations),
                observed_outcome=observed_outcome,
            )
        )
    if len({run.digest for run in runs}) != VEHICLE_COUNT:
        raise RuntimeError("vehicle order is not unique")
    return runs, t0, end_t, end_sim_ms


def _report_record(observed: ObservedSnapshot, synthetic_code: str) -> dict[str, object]:
    payload = observed.model_dump(mode="json")
    record: dict[str, object] = {"synthetic_code": synthetic_code}
    for field in _REPORT_FIELDS:
        record[field] = payload[field]
    return record


def _vehicle_record(run: _Run, synthetic_code: str) -> dict[str, object]:
    in_timeline = [obs for obs in run.observations if obs.delivered_sim_ms >= run.t0_sim_ms]
    if not in_timeline:
        raise RuntimeError("a vehicle has no report on the recorded timeline")
    first = in_timeline[0]
    profiles = {obs.vehicle_profile for obs in run.observations}
    targets = {obs.target_version for obs in run.observations}
    packages = {obs.package_size_bytes for obs in run.observations}
    if len(profiles) != 1 or len(targets) != 1 or len(packages) != 1:
        raise RuntimeError("a recorded report stream changes its fixed vehicle attributes")
    return {
        "synthetic_code": synthetic_code,
        "profile": first.vehicle_profile,
        "starting_version": first.reported_version,
        "target_version": first.target_version,
        "package_size_bytes": first.package_size_bytes,
    }


def _finding_definition(
    vehicle_index: int,
    finding: Finding,
    codes: Sequence[str],
    table: _TextTable,
) -> dict[str, object]:
    return {
        "occurrence_id": finding.occurrence_id,
        "synthetic_code": codes[vehicle_index],
        "code": finding.code,
        "scope": finding.scope,
        "classification": finding.classification.value,
        "severity": finding.severity.value,
        "evidence_grade": finding.evidence_grade.value,
        "first_seen_sim_ms": finding.first_seen_sim_ms,
        "detected_sim_ms": finding.detected_sim_ms,
        "threshold": table.add(finding.threshold),
        "suggested_next_check": table.add(finding.suggested_next_check),
        "uncertainty": table.add(finding.uncertainty),
    }


def _finding_values(
    finding: Finding,
    synthetic_code: str,
    table: _TextTable,
    finding_index: dict[tuple[str, str], int],
) -> dict[str, object]:
    state = finding.model_dump(mode="json")
    reason = state["status_reason"]
    return {
        "finding": finding_index[(synthetic_code, state["occurrence_id"])],
        "status": state["status"],
        "status_reason": None if reason is None else table.add(reason),
        "last_seen_sim_ms": state["last_seen_sim_ms"],
        "resolved_sim_ms": state["resolved_sim_ms"],
        "resolution": state["resolution"],
        "sample_refs": state["sample_refs"],
        "compared_values": state["compared_values"],
    }


def _step_result(
    result: DiagnosticResult,
    synthetic_code: str,
    table: _TextTable,
    finding_index: dict[tuple[str, str], int],
) -> dict[str, object]:
    payload = result.model_dump(mode="json")
    return {
        "summary": result.summary.value,
        "summary_detail": table.add(result.summary_detail),
        "summary_evidence_grade": result.summary_evidence_grade.value,
        "fresh_valid_samples": result.fresh_valid_samples,
        "findings": [
            _finding_values(finding, synthetic_code, table, finding_index)
            for finding in result.findings
        ],
        "assessment": payload["assessment"],
        "checks": [
            {
                "code": check["code"],
                "result": check["result"],
                "reason_code": check["reason_code"],
                "reason": table.add(check["reason"]),
                "window_start_sim_ms": check["window_start_sim_ms"],
                "required_ms": check["required_ms"],
                "occurrence_id": check["occurrence_id"],
            }
            for check in payload["checks"]
        ],
        "suspended": list(payload["suspended"]),
    }


def _event_record(event: DiagnosticEvent, table: _TextTable) -> dict[str, object]:
    payload = event.model_dump(mode="json")
    evidence = payload["evidence"]
    return {
        "event_index": payload["event_index"],
        "event_type": payload["event_type"],
        "sim_ms": payload["sim_ms"],
        "code": payload["code"],
        "occurrence_id": payload["occurrence_id"],
        "status_after": payload["status_after"],
        "evidence": {
            "phase": evidence["phase"],
            "sim_ms": evidence["sim_ms"],
            "sample_refs": evidence["sample_refs"],
            "compared_values": evidence["compared_values"],
            "threshold": table.add(evidence["threshold"]),
            "reason": evidence["reason"],
        },
    }


def _static_fingerprint(finding: Finding) -> tuple[object, ...]:
    return (
        finding.occurrence_id,
        finding.code,
        finding.scope,
        finding.classification.value,
        finding.severity.value,
        finding.evidence_grade.value,
        finding.first_seen_sim_ms,
        finding.detected_sim_ms,
        finding.threshold,
        finding.suggested_next_check,
        finding.uncertainty,
    )


def _assemble_parts(
    ordered: Sequence[_Run], t0: int, end_t: int, end_sim_ms: int
) -> tuple[dict[str, object], dict[str, object]]:
    codes = [f"SYN-VEH-{FIRST_VEHICLE_NUMBER + i:03d}" for i in range(len(ordered))]
    t_values = list(range(0, end_t + 1, STEP_SECONDS))
    split_sim_ms = t0 + SPLIT_T * 1000

    # The finding catalog is global: part 1 defines findings detected by 600 s, part 2 would
    # append any finding first detected later. In this recording all three are in part 1.
    findings_global: list[tuple[int, Finding]] = []
    for vehicle_index, run in enumerate(ordered):
        for finding in run.steps[-1].findings:
            findings_global.append((vehicle_index, finding))
    findings_global.sort(
        key=lambda item: (
            item[1].detected_sim_ms,
            item[1].code,
            codes[item[0]],
            item[1].occurrence_id,
        )
    )
    finding_index = {
        (codes[vehicle_index], finding.occurrence_id): position
        for position, (vehicle_index, finding) in enumerate(findings_global)
    }
    if len(finding_index) != len(findings_global):
        raise RuntimeError("two findings of one vehicle share an occurrence id")

    # A finding's static fields must not change between steps, and every step finding must be
    # present in the final result.
    for run in ordered:
        final_by_id = {finding.occurrence_id: finding for finding in run.steps[-1].findings}
        for result in run.steps:
            for finding in result.findings:
                final = final_by_id.get(finding.occurrence_id)
                if final is None or _static_fingerprint(finding) != _static_fingerprint(final):
                    raise RuntimeError("a finding's static values changed between steps")

    table = _TextTable()

    def build_steps(part_one: bool) -> list[dict[str, object]]:
        steps: list[dict[str, object]] = []
        for position, t in enumerate(t_values):
            if (t <= SPLIT_T) != part_one:
                continue
            results = [
                _step_result(run.steps[position], codes[vehicle_index], table, finding_index)
                for vehicle_index, run in enumerate(ordered)
            ]
            steps.append({"t": t, "sim_ms": t0 + t * 1000, "results": results})
        return steps

    def build_events(part_one: bool) -> list[dict[str, object]]:
        collected: list[tuple[int, int, int, DiagnosticEvent]] = []
        for vehicle_index, run in enumerate(ordered):
            for event in run.steps[-1].events:
                if (event.sim_ms <= split_sim_ms) == part_one:
                    collected.append((event.sim_ms, event.event_index, vehicle_index, event))
        collected.sort(key=lambda item: (item[0], item[1], item[2]))
        return [_event_record(event, table) for _, _, _, event in collected]

    def build_catalog(part_one: bool) -> list[dict[str, object]]:
        return [
            _finding_definition(vehicle_index, finding, codes, table)
            for vehicle_index, finding in findings_global
            if (finding.detected_sim_ms <= split_sim_ms) == part_one
        ]

    def build_reports(part_one: bool) -> list[dict[str, object]]:
        collected: list[tuple[int, int, int, dict[str, object]]] = []
        for vehicle_index, run in enumerate(ordered):
            for observed in run.observations:
                if observed.delivered_sim_ms < t0 or observed.delivered_sim_ms > end_sim_ms:
                    continue
                if (observed.delivered_sim_ms <= split_sim_ms) != part_one:
                    continue
                collected.append(
                    (
                        observed.delivered_sim_ms,
                        vehicle_index,
                        observed.source_sequence,
                        _report_record(observed, codes[vehicle_index]),
                    )
                )
        collected.sort(key=lambda item: (item[0], item[1], item[2]))
        return [item[3] for item in collected]

    vehicles = [
        _vehicle_record(run, codes[vehicle_index]) for vehicle_index, run in enumerate(ordered)
    ]

    steps1 = build_steps(part_one=True)
    findings1 = build_catalog(part_one=True)
    events1 = build_events(part_one=True)
    reports1 = build_reports(part_one=True)
    texts1 = table.values()

    steps2 = build_steps(part_one=False)
    findings2 = build_catalog(part_one=False)
    events2 = build_events(part_one=False)
    reports2 = build_reports(part_one=False)
    texts2 = table.values()[len(texts1) :]

    first_result = ordered[0].steps[0]
    policy_version = first_result.policy_version
    policy_hash = first_result.policy_hash
    for run in ordered:
        for result in run.steps:
            if result.policy_version != policy_version or result.policy_hash != policy_hash:
                raise RuntimeError("the recorded diagnostic results disagree on the policy")

    part1: dict[str, object] = {
        "format": FORMAT,
        "part": 1,
        "from_t": 0,
        "to_t": SPLIT_T,
        "step_ms": STEP_MS,
        "t0_sim_ms": t0,
        "engine_version": ENGINE_VERSION,
        "policy_version": policy_version,
        "policy_hash": policy_hash,
        "vehicles": vehicles,
        "texts": texts1,
        "findings": findings1,
        "reports": reports1,
        "steps": steps1,
        "events": events1,
    }
    part2: dict[str, object] = {
        "format": FORMAT,
        "part": 2,
        "from_t": SPLIT_T + STEP_SECONDS,
        "to_t": end_t,
        "step_ms": STEP_MS,
        "t0_sim_ms": t0,
        "engine_version": ENGINE_VERSION,
        "policy_version": policy_version,
        "policy_hash": policy_hash,
        "vehicles": vehicles,
        "texts": texts2,
        "findings": findings2,
        "reports": reports2,
        "steps": steps2,
        "events": events2,
        "end": {
            "t": end_t,
            "sim_ms": end_sim_ms,
            "observed_outcome": {
                codes[vehicle_index]: run.observed_outcome
                for vehicle_index, run in enumerate(ordered)
            },
        },
    }
    return part1, part2


def _encode(part: dict[str, object]) -> bytes:
    return (
        json.dumps(part, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def build_parts(configs: Sequence[SimulationConfig] | None = None) -> dict[str, bytes]:
    """Run the real engine and return the canonical bytes of every recording part.

    ``configs`` exists for invariance checks: the result depends only on the observed data,
    never on configuration order, seed, vehicle identifier or case label.
    """

    if configs is None:
        configs = [core_config(case) for case in CASES]
    runs, t0, end_t, end_sim_ms = _capture(configs)
    ordered = sorted(runs, key=lambda run: run.digest)
    part1, part2 = _assemble_parts(ordered, t0, end_t, end_sim_ms)
    RecordingPart.model_validate(part1)
    RecordingPart.model_validate(part2)
    files = {"part-1.json": _encode(part1), "part-2.json": _encode(part2)}
    total = sum(len(data) for data in files.values())
    if total >= MAX_TOTAL_BYTES:
        raise RuntimeError(f"the recording is {total} bytes; it must stay under {MAX_TOTAL_BYTES}")
    return files


# ----------------------------------------------------------------------------------- check


def _extra_recording_files(directory: Path, expected: Sequence[str]) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(path.name for path in directory.glob("*.json") if path.name not in set(expected))


def check_recording(
    directory: Path = RECORDING_DIR, files: dict[str, bytes] | None = None
) -> list[str]:
    """Return every way the committed recording differs from a fresh regeneration."""

    expected = build_parts() if files is None else files
    problems: list[str] = []
    for name, data in expected.items():
        path = directory / name
        if not path.is_file():
            problems.append(f"{name} is missing")
            continue
        actual = path.read_bytes()
        if actual != data:
            problems.append(
                f"{name} differs: committed {len(actual)} bytes, regenerated {len(data)} bytes"
            )
    for name in _extra_recording_files(directory, list(expected)):
        problems.append(f"unexpected recording file {name}")
    return problems


def _describe_part(name: str, data: bytes) -> str:
    part = json.loads(data)
    return (
        f"{name}: {len(data)} bytes, {len(part['steps'])} steps, {len(part['reports'])} reports, "
        f"{len(part['findings'])} findings, {len(part['events'])} events"
    )


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export or check the recorded three-vehicle diagnostic comparison."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="regenerate the recording in memory and compare its bytes with the files on disk",
    )
    parser.add_argument(
        "--directory",
        type=Path,
        default=RECORDING_DIR,
        help="directory of the recording files (default: frontend/public/recording)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments(argv)
    files = build_parts()
    if args.check:
        problems = check_recording(args.directory, files)
        if problems:
            for problem in problems:
                print(f"recording check: {problem}", file=sys.stderr)
            return 1
        total = sum(len(data) for data in files.values())
        print(
            f"recording matches: {_describe_part('part-1.json', files['part-1.json'])}; "
            f"{_describe_part('part-2.json', files['part-2.json'])}; total {total} bytes"
        )
        return 0
    args.directory.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (args.directory / name).write_bytes(data)
    total = sum(len(data) for data in files.values())
    print(f"wrote {_describe_part('part-1.json', files['part-1.json'])}")
    print(f"wrote {_describe_part('part-2.json', files['part-2.json'])}")
    print(f"recording total: {total} bytes across {len(files)} files (limit {MAX_TOTAL_BYTES})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
