"""Versioned, read-only diagnostic thresholds independent of scenario settings."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from functools import lru_cache
from importlib.resources import files
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ota_sim.diagnostics.contracts import (
    EvidenceGrade,
    FindingClassification,
    Severity,
)

KNOWN_RULE_CODES = (
    "TELEMETRY_STALE",
    "DOWNLOAD_STALLED",
    "NETWORK_THROUGHPUT_LOW",
    "PROGRESS_REPORTING_MISMATCH",
    "EXCESSIVE_RETRIES",
)


class RuleDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    severity: Severity
    classification: FindingClassification
    evidence_grade: EvidenceGrade
    suggested_next_check: str = Field(min_length=1)
    uncertainty: str = Field(min_length=1)


class DiagnosticPolicy(BaseModel):
    """Frozen policy. Its canonical JSON hash identifies the exact rule profile."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    schema_version: Literal[1] = 1
    policy_id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    profile: str = Field(min_length=1)
    expected_heartbeat_ms: int = Field(gt=0)
    telemetry_stale_after_heartbeats: int = Field(default=3, ge=1)
    telemetry_recovery_samples: int = Field(default=2, ge=2)
    download_stalled_after_ms: int = Field(gt=0)
    throughput_low_window_ms: int = Field(gt=0)
    throughput_low_lt_mbps: Decimal = Field(gt=0, allow_inf_nan=False)
    throughput_low_sustained_ms: int = Field(gt=0)
    throughput_recovery_gte_mbps: Decimal = Field(gt=0, allow_inf_nan=False)
    throughput_recovery_sustained_ms: int = Field(gt=0)
    progress_mismatch_gt_pp: Decimal = Field(gt=0, allow_inf_nan=False)
    progress_mismatch_sustained_ms: int = Field(gt=0)
    progress_mismatch_clear_lte_pp: Decimal = Field(ge=0, allow_inf_nan=False)
    progress_mismatch_clear_sustained_ms: int = Field(gt=0)
    finding_cooldown_ms: int = Field(ge=0)
    excessive_retries_window_ms: int = Field(gt=0)
    excessive_retries_gt: int = Field(ge=1)
    excessive_retries_clear_quiet_ms: int = Field(gt=0)
    evidence_sample_limit: int = Field(default=16, ge=2)
    rules: dict[str, RuleDefinition]

    @model_validator(mode="after")
    def validate_policy(self) -> Self:
        for code in KNOWN_RULE_CODES:
            if code not in self.rules:
                raise ValueError(f"policy is missing rule metadata for {code}")
        if self.throughput_low_lt_mbps >= self.throughput_recovery_gte_mbps:
            raise ValueError("low-throughput threshold must be below its recovery threshold")
        if self.progress_mismatch_clear_lte_pp >= self.progress_mismatch_gt_pp:
            raise ValueError("mismatch clear threshold must be below its detection threshold")
        if self.evidence_sample_limit < 2:
            raise ValueError("evidence_sample_limit must keep at least two references")
        return self

    @property
    def telemetry_stale_after_ms(self) -> int:
        return self.expected_heartbeat_ms * self.telemetry_stale_after_heartbeats

    def canonical_json(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )

    @property
    def policy_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    def rule(self, code: str) -> RuleDefinition:
        return self.rules[code]


def _load_policy_bytes(raw: bytes) -> DiagnosticPolicy:
    data = json.loads(raw.decode("utf-8"))
    return DiagnosticPolicy.model_validate(data)


@lru_cache(maxsize=1)
def load_policy_v1() -> DiagnosticPolicy:
    """Load the packaged default profile once. Callers cannot mutate the frozen result."""

    raw = files("ota_sim.diagnostics").joinpath("policy_v1.json").read_bytes()
    return _load_policy_bytes(raw)
