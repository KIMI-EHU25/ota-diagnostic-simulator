"""Versioned, read-only diagnostic thresholds independent of scenario settings."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Iterator, Mapping
from decimal import Decimal
from functools import lru_cache
from importlib.resources import files
from types import MappingProxyType
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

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

# The five classic rules are required in every policy.  Policy 1.1.0 adds the
# terminal VERIFICATION_FAILED finding; older policies deliberately do not
# know it.
OPTIONAL_RULE_CODES = ("VERIFICATION_FAILED",)


class RuleDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    severity: Severity
    classification: FindingClassification
    evidence_grade: EvidenceGrade
    suggested_next_check: str = Field(min_length=1)
    uncertainty: str = Field(min_length=1)


class _ReadOnlyRules(Mapping[str, RuleDefinition]):
    """An immutable view over a private copy of the rule definitions."""

    __slots__ = ("_rules",)

    def __init__(self, rules: Mapping[str, RuleDefinition]) -> None:
        frozen = {
            code: rule if isinstance(rule, RuleDefinition) else RuleDefinition.model_validate(rule)
            for code, rule in rules.items()
        }
        object.__setattr__(self, "_rules", MappingProxyType(frozen))

    def __getitem__(self, code: str) -> RuleDefinition:
        return self._rules[code]

    def __iter__(self) -> Iterator[str]:
        return iter(self._rules)

    def __len__(self) -> int:
        return len(self._rules)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def __repr__(self) -> str:
        return f"{type(self).__name__}({dict(self._rules)!r})"

    def __copy__(self) -> Self:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        copied = type(self)({code: copy.deepcopy(rule, memo) for code, rule in self._rules.items()})
        memo[id(self)] = copied
        return copied

    def __reduce__(self) -> tuple[type[Self], tuple[dict[str, RuleDefinition]]]:
        return type(self), (dict(self._rules),)

    def copy(self) -> dict[str, RuleDefinition]:
        """Return a plain dict that is not linked to the policy."""
        return dict(self._rules)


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

    @field_validator("rules", mode="after")
    @classmethod
    def freeze_rules(cls, rules: dict[str, RuleDefinition]) -> _ReadOnlyRules:
        return _ReadOnlyRules(rules)

    @field_serializer("rules")
    def serialize_rules(self, rules: Mapping[str, RuleDefinition]) -> dict[str, RuleDefinition]:
        return dict(rules)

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

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        """Copy the policy, re-freezing and validating rules replaced by ``update``."""
        if update is not None and "rules" in update:
            return type(self).model_validate({**self.__dict__, **update})
        return super().model_copy(update=update, deep=deep)

    def copy(
        self,
        *,
        include: set[str] | Mapping[str, Any] | None = None,
        exclude: set[str] | Mapping[str, Any] | None = None,
        update: dict[str, Any] | None = None,
        deep: bool = False,
    ) -> Self:
        """Deprecated Pydantic copy that validates and freezes replaced rules.

        ``copy(update={"rules": ...})`` re-validates the replacement exactly like
        ``model_copy(update={"rules": ...})``. Copies that do not replace ``rules`` keep
        Pydantic's deprecated ``include``, ``exclude`` and ``deep`` behaviour.
        """
        if update is not None and "rules" in update:
            validated = self.model_copy(update=update)
            update = {**update, "rules": validated.rules}
        return super().copy(include=include, exclude=exclude, update=update, deep=deep)

    @classmethod
    def model_construct(cls, _fields_set: set[str] | None = None, **values: Any) -> Self:
        """Construct without validation while still freezing any rules mapping."""
        policy = super().model_construct(_fields_set=_fields_set, **values)
        if "rules" in policy.__dict__ and not isinstance(policy.__dict__["rules"], _ReadOnlyRules):
            policy.__dict__["rules"] = _ReadOnlyRules(policy.__dict__["rules"])
        return policy


def _load_policy_bytes(raw: bytes) -> DiagnosticPolicy:
    data = json.loads(raw.decode("utf-8"))
    return DiagnosticPolicy.model_validate(data)


@lru_cache(maxsize=1)
def load_policy_v1() -> DiagnosticPolicy:
    """Load the 1.0.0 policy once. Callers cannot mutate the frozen result.

    The name is historical: schema version 1 is shared by every policy file.
    Stored 1.0.0 sessions keep this exact policy and its old texts.
    """

    raw = files("ota_sim.diagnostics").joinpath("policy_v1.json").read_bytes()
    return _load_policy_bytes(raw)


@lru_cache(maxsize=1)
def load_policy_v1_1() -> DiagnosticPolicy:
    """Load the 1.1.0 policy once: new stalls texts and VERIFICATION_FAILED."""

    raw = files("ota_sim.diagnostics").joinpath("policy_v1_1.json").read_bytes()
    return _load_policy_bytes(raw)


@lru_cache(maxsize=1)
def load_default_policy() -> DiagnosticPolicy:
    """The policy a new session uses."""

    return load_policy_v1_1()


def seed_policies() -> tuple[DiagnosticPolicy, ...]:
    """Both packaged policies, in version order, for the seed command."""

    return (load_policy_v1(), load_policy_v1_1())


def policy_from_stored(
    policy_hash: str, version: str, canonical_json: str
) -> DiagnosticPolicy:
    """Parse a stored policy only when its text hashes to the stored hash.

    A damaged, unknown or replaced policy is refused; it is never substituted
    with the newest packaged policy.
    """

    if hashlib.sha256(canonical_json.encode("utf-8")).hexdigest() != policy_hash:
        raise ValueError("stored policy text does not have its stored hash")
    policy = DiagnosticPolicy.model_validate_json(canonical_json)
    if policy.policy_hash != policy_hash or policy.version != version:
        raise ValueError("stored policy does not match its hash and version")
    return policy


def load_policy_by_hash(policy_hash: str) -> DiagnosticPolicy | None:
    """Return a packaged policy by its canonical hash, or None."""

    for policy in seed_policies():
        if policy.policy_hash == policy_hash:
            return policy
    return None
