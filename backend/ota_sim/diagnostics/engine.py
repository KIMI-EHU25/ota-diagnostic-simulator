"""Pure observed-data diagnostics: no simulator, database, or web dependencies."""

from __future__ import annotations

import hashlib
import itertools
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from ota_sim.diagnostics.contracts import (
    RULES,
    SIXTH,
    Assessment,
    Check,
    DiagnosticEvent,
    DiagnosticEventType,
    DiagnosticResult,
    EvidenceGrade,
    Finding,
    FindingEvidence,
    FindingStatus,
    JsonScalar,
    Resolution,
    SummaryCode,
    aggregate,
)
from ota_sim.diagnostics.evidence import (
    SELECTION_KEYS,
    Choice,
    choose,
    held_since,
    in_force,
    quiet_since,
    rate_begin,
    rate_held_since,
    retries_counted,
)
from ota_sim.diagnostics.memory import DiagnosticMemory
from ota_sim.diagnostics.policy import DiagnosticPolicy
from ota_sim.observation.contracts import ObservedSnapshot, OtaStage

_EVALUATION_STEP_MS = 1000
_SCOPE = "session"
_SUCCESS_PATH_AFTER_TRANSFER = frozenset(
    {
        OtaStage.VERIFYING,
        OtaStage.READY_TO_INSTALL,
        OtaStage.INSTALLING,
        OtaStage.POST_INSTALL_CHECK,
        OtaStage.COMPLETED,
    }
)
_RULE_ORDER = (
    "DOWNLOAD_STALLED",
    "NETWORK_THROUGHPUT_LOW",
    "PROGRESS_REPORTING_MISMATCH",
    "EXCESSIVE_RETRIES",
    "TELEMETRY_STALE",
)


def _coerce_report_row(item: ObservedSnapshot | Mapping[str, Any]) -> ObservedSnapshot:
    """Admit a stored report row; columns outside the observation model are ignored."""

    if isinstance(item, ObservedSnapshot):
        return item
    if isinstance(item, Mapping):
        values = {name: item[name] for name in ObservedSnapshot.model_fields if name in item}
        return ObservedSnapshot.model_validate(values)
    raise TypeError("report rows must be ObservedSnapshot values or mappings")


def _coerce_finding_row(item: Finding | Mapping[str, Any], policy: DiagnosticPolicy) -> Finding:
    """Admit a stored finding row, filling policy identity from the restore policy."""

    if isinstance(item, Finding):
        finding = item
    elif isinstance(item, Mapping):
        values = {name: item[name] for name in Finding.model_fields if name in item}
        values.setdefault("policy_version", policy.version)
        values.setdefault("policy_hash", policy.policy_hash)
        finding = Finding.model_validate(values)
    else:
        raise TypeError("finding rows must be Finding values or mappings")
    if finding.policy_version != policy.version or finding.policy_hash != policy.policy_hash:
        raise ValueError("finding row policy identity does not match the restore policy")
    return finding


def _coerce_event_row(
    item: DiagnosticEvent | Mapping[str, Any],
) -> DiagnosticEvent:
    """Admit a stored diagnostic event row; columns outside the event model are ignored."""

    if isinstance(item, DiagnosticEvent):
        return item
    if isinstance(item, Mapping):
        values = {name: item[name] for name in DiagnosticEvent.model_fields if name in item}
        return DiagnosticEvent.model_validate(values)
    raise TypeError("diagnostic event rows must be DiagnosticEvent values or mappings")


class DiagnosticEngine:
    """Incrementally evaluates observations every virtual second.

    Public inputs are observed snapshots and the evaluation virtual time. The
    policy is fixed at construction. Internal rule memory is derived solely from
    those inputs and never contains laboratory or simulator state.
    """

    def __init__(self, policy: DiagnosticPolicy) -> None:
        self.policy = policy
        self._last_evaluated_sim_ms: int | None = None
        self._latest: ObservedSnapshot | None = None
        self._latest_heartbeat: ObservedSnapshot | None = None
        self._last_heartbeat_delivered_sim_ms: int | None = None
        self._heartbeat_gap_sequences: set[int] = set()
        self._source_gap_sequences: set[int] = set()
        self._stale_generation = 0
        self._last_accepted_stale_generation = 0
        self._accepted: list[ObservedSnapshot] = []
        self._seen_delivery_sequences: set[int] = set()
        self._max_accepted_sequence = 0
        self._max_accepted_source_sim_ms = -1
        self._fresh_epoch_start_sim_ms: int | None = None
        self._fresh_epoch_start_delivered_sim_ms: int | None = None
        self._stale_recovery_count = 0
        self._stale_recovery_last_source_ms: int | None = None
        self._stale_recovery_first_source_ms: int | None = None
        self._stale_recovery_first_delivered_sim_ms: int | None = None
        self._findings: dict[str, Finding] = {}
        self._active_occurrence: dict[str, str] = {}
        self._occurrence_counts: dict[str, int] = {}
        self._cooldown_until: dict[str, int] = {}
        self._evidence_reset_sim_ms: dict[str, int] = {}
        self._pending_start: dict[str, int] = {}
        self._low_recovery_start: int | None = None
        self._low_pattern_start_sim_ms: int | None = None
        self._mismatch_clear_start: int | None = None
        self._retry_quiet_reset_sim_ms: int | None = None
        self._retry_events: list[int] = []
        self._retry_event_sequences: list[int] = []
        self._retry_event_source_sims: list[int] = []
        self._events: list[DiagnosticEvent] = []
        self._accepted_observation_count = 0
        self._ignored_delivery_count = 0
        self._failure_reason: str | None = None

    # ------------------------------------------------------------------ public

    def evaluate(
        self,
        observations: Sequence[ObservedSnapshot],
        evaluation_sim_ms: int,
    ) -> DiagnosticResult:
        """Advance to ``evaluation_sim_ms``, ingesting only delivered observations."""

        if self._failure_reason is not None:
            raise RuntimeError(self._failure_reason)
        if isinstance(evaluation_sim_ms, bool) or not isinstance(evaluation_sim_ms, int):
            raise TypeError("evaluation_sim_ms must be an integer")
        if evaluation_sim_ms < 0:
            raise ValueError("evaluation_sim_ms must be non-negative")
        if (
            self._last_evaluated_sim_ms is not None
            and evaluation_sim_ms < self._last_evaluated_sim_ms
        ):
            raise ValueError("evaluation time must not move backwards")
        for item in observations:
            if not isinstance(item, ObservedSnapshot):
                raise TypeError("diagnostic history accepts ObservedSnapshot values only")

        try:
            if (
                self._last_evaluated_sim_ms is not None
                and evaluation_sim_ms == self._last_evaluated_sim_ms
            ):
                return self._result(evaluation_sim_ms)
            ordered = sorted(
                observations,
                key=lambda obs: (obs.delivered_sim_ms, obs.source_sequence, obs.source_sim_ms),
            )
            if self._last_evaluated_sim_ms is None:
                next_tick = 0
            else:
                next_tick = (
                    (self._last_evaluated_sim_ms // _EVALUATION_STEP_MS) + 1
                ) * _EVALUATION_STEP_MS
            while next_tick <= evaluation_sim_ms:
                before_count = len(self._accepted)
                self._ingest_delivered_at(ordered, next_tick)
                self._evaluate_tick(next_tick, self._accepted[before_count:])
                self._last_evaluated_sim_ms = next_tick
                next_tick += _EVALUATION_STEP_MS
            if self._last_evaluated_sim_ms is not None and (
                self._last_evaluated_sim_ms < evaluation_sim_ms
            ):
                # Keep non-aligned queries well-defined without pretending another full tick
                # passed.
                before_count = len(self._accepted)
                self._ingest_delivered_at(ordered, evaluation_sim_ms)
                self._evaluate_tick(evaluation_sim_ms, self._accepted[before_count:])
                self._last_evaluated_sim_ms = evaluation_sim_ms
            return self._result(evaluation_sim_ms)
        except Exception as error:
            # Rule state may be half-applied, so this engine instance never evaluates
            # again. A new engine starts from clean state. Argument validation above is
            # outside this block and does not poison the engine.
            self._failure_reason = (
                "diagnostic engine is unusable after an unexpected evaluation error "
                f"({type(error).__name__}: {error}); create a new engine instance"
            )
            raise RuntimeError(self._failure_reason) from error

    # ---------------------------------------------------------- checkpoint memory

    def export_memory(self) -> DiagnosticMemory:
        """Return the rule memory needed to continue from a checkpoint.

        Delivered reports, findings and diagnostic events are deliberately not
        part of this value; ``restore`` reads them from their own rows. A
        poisoned engine has no valid rule memory and cannot be exported.
        """

        if self._failure_reason is not None:
            raise RuntimeError("cannot export memory from a failed diagnostic engine")
        return DiagnosticMemory(
            memory_version=2,
            last_evaluated_sim_ms=self._last_evaluated_sim_ms,
            heartbeat_gap_sequences=sorted(self._heartbeat_gap_sequences),
            source_gap_sequences=sorted(self._source_gap_sequences),
            stale_generation=self._stale_generation,
            last_accepted_stale_generation=self._last_accepted_stale_generation,
            fresh_epoch_start_sim_ms=self._fresh_epoch_start_sim_ms,
            fresh_epoch_start_delivered_sim_ms=self._fresh_epoch_start_delivered_sim_ms,
            stale_recovery_count=self._stale_recovery_count,
            stale_recovery_last_source_ms=self._stale_recovery_last_source_ms,
            stale_recovery_first_source_ms=self._stale_recovery_first_source_ms,
            stale_recovery_first_delivered_sim_ms=(self._stale_recovery_first_delivered_sim_ms),
            cooldown_until=dict(sorted(self._cooldown_until.items())),
            evidence_reset_sim_ms=dict(sorted(self._evidence_reset_sim_ms.items())),
            pending_start=dict(sorted(self._pending_start.items())),
            low_recovery_start=self._low_recovery_start,
            low_pattern_start_sim_ms=self._low_pattern_start_sim_ms,
            mismatch_clear_start=self._mismatch_clear_start,
            retry_quiet_reset_sim_ms=self._retry_quiet_reset_sim_ms,
            retry_events=list(self._retry_events),
            retry_event_sequences=list(self._retry_event_sequences),
            retry_event_source_sims=list(self._retry_event_source_sims),
        )

    @classmethod
    def restore(
        cls,
        policy: DiagnosticPolicy,
        memory: DiagnosticMemory | Mapping[str, Any],
        reports: Iterable[ObservedSnapshot | Mapping[str, Any]] = (),
        findings: Iterable[Finding | Mapping[str, Any]] = (),
        events: Iterable[DiagnosticEvent | Mapping[str, Any]] = (),
    ) -> DiagnosticEngine:
        """Rebuild an engine from rule memory and its stored rows.

        ``reports`` holds every delivered report row processed at or before the
        checkpoint, including repeated and late audit rows. Rows are replayed in
        the same order as ``evaluate`` (delivery time, sequence, source time);
        only the acceptance predicate of ``_ingest_delivered_at`` runs. No rule
        is evaluated, no finding changes and no event is emitted. Rows delivered
        after ``last_evaluated_sim_ms`` do not belong to this checkpoint.

        ``findings`` and ``events`` are the session's stored rows. Findings
        rebuild ``_findings``, ``_active_occurrence`` and ``_occurrence_counts``;
        events rebuild ``_events`` in contiguous ``event_index`` order. A
        finding row without policy identity receives the restore policy's.
        """

        if not isinstance(memory, DiagnosticMemory):
            memory = DiagnosticMemory.model_validate(memory)
        engine = cls(policy)

        rows = [_coerce_report_row(item) for item in reports]
        evaluated_to = memory.last_evaluated_sim_ms
        if evaluated_to is None:
            processed: list[ObservedSnapshot] = []
        else:
            processed = [obs for obs in rows if obs.delivered_sim_ms <= evaluated_to]
        processed.sort(
            key=lambda obs: (
                obs.delivered_sim_ms,
                obs.source_sequence,
                obs.source_sim_ms,
            )
        )

        accepted: list[ObservedSnapshot] = []
        seen: set[int] = set()
        ignored = 0
        max_accepted_sequence = 0
        max_accepted_source_sim_ms = -1
        for obs in processed:
            if obs.source_sequence in seen:
                continue
            seen.add(obs.source_sequence)
            if (
                obs.source_sequence <= max_accepted_sequence
                or obs.source_sim_ms < max_accepted_source_sim_ms
            ):
                ignored += 1
                continue
            accepted.append(obs)
            max_accepted_sequence = obs.source_sequence
            max_accepted_source_sim_ms = obs.source_sim_ms

        engine._accepted = accepted
        engine._latest = accepted[-1] if accepted else None
        engine._latest_heartbeat = next((obs for obs in reversed(accepted) if obs.heartbeat), None)
        engine._last_heartbeat_delivered_sim_ms = (
            engine._latest_heartbeat.delivered_sim_ms
            if engine._latest_heartbeat is not None
            else None
        )
        engine._seen_delivery_sequences = seen
        engine._max_accepted_sequence = max_accepted_sequence
        engine._max_accepted_source_sim_ms = max_accepted_source_sim_ms
        engine._accepted_observation_count = len(accepted)
        engine._ignored_delivery_count = ignored

        engine._last_evaluated_sim_ms = memory.last_evaluated_sim_ms
        engine._heartbeat_gap_sequences = set(memory.heartbeat_gap_sequences)
        engine._source_gap_sequences = set(memory.source_gap_sequences)
        engine._stale_generation = memory.stale_generation
        engine._last_accepted_stale_generation = memory.last_accepted_stale_generation
        engine._fresh_epoch_start_sim_ms = memory.fresh_epoch_start_sim_ms
        engine._fresh_epoch_start_delivered_sim_ms = memory.fresh_epoch_start_delivered_sim_ms
        engine._stale_recovery_count = memory.stale_recovery_count
        engine._stale_recovery_last_source_ms = memory.stale_recovery_last_source_ms
        engine._stale_recovery_first_source_ms = memory.stale_recovery_first_source_ms
        engine._stale_recovery_first_delivered_sim_ms = memory.stale_recovery_first_delivered_sim_ms
        engine._cooldown_until = dict(memory.cooldown_until)
        engine._evidence_reset_sim_ms = dict(memory.evidence_reset_sim_ms)
        engine._pending_start = dict(memory.pending_start)
        engine._low_recovery_start = memory.low_recovery_start
        engine._low_pattern_start_sim_ms = memory.low_pattern_start_sim_ms
        engine._mismatch_clear_start = memory.mismatch_clear_start
        engine._retry_quiet_reset_sim_ms = memory.retry_quiet_reset_sim_ms
        engine._retry_events = list(memory.retry_events)
        engine._retry_event_sequences = list(memory.retry_event_sequences)
        engine._retry_event_source_sims = list(memory.retry_event_source_sims)

        accepted_sequences = {obs.source_sequence for obs in accepted}
        marker_sets = (
            ("heartbeat gap", engine._heartbeat_gap_sequences),
            ("source gap", engine._source_gap_sequences),
            ("retry event", set(engine._retry_event_sequences)),
        )
        for label, sequences in marker_sets:
            if not sequences <= accepted_sequences:
                raise ValueError(
                    f"{label} memory refers to a report sequence not present in the "
                    "passed report rows"
                )

        by_occurrence: dict[str, Finding] = {}
        active: dict[str, str] = {}
        occurrence_counts: dict[str, int] = {}
        for item in findings:
            finding = _coerce_finding_row(item, policy)
            if finding.occurrence_id in by_occurrence:
                raise ValueError(f"duplicate finding row for occurrence {finding.occurrence_id}")
            if finding.status in {FindingStatus.OPEN, FindingStatus.SUSPENDED}:
                if finding.code in active:
                    raise ValueError(f"more than one active finding row for code {finding.code}")
                active[finding.code] = finding.occurrence_id
            by_occurrence[finding.occurrence_id] = finding
            occurrence_counts[finding.code] = occurrence_counts.get(finding.code, 0) + 1
        engine._findings = dict(sorted(by_occurrence.items()))
        engine._active_occurrence = dict(sorted(active.items()))
        engine._occurrence_counts = dict(sorted(occurrence_counts.items()))

        event_rows = sorted(
            (_coerce_event_row(item) for item in events),
            key=lambda event: event.event_index,
        )
        if [event.event_index for event in event_rows] != list(range(len(event_rows))):
            raise ValueError("diagnostic event rows must have contiguous event_index values from 0")
        for event in event_rows:
            finding = by_occurrence.get(event.occurrence_id)
            if finding is None:
                raise ValueError("diagnostic event refers to a finding row that was not passed")
            if finding.code != event.code:
                raise ValueError("diagnostic event code does not match its finding row")
        engine._events = event_rows
        if memory.memory_version == 1:
            # The old checkpoint had no remembered pattern start.  Rebuild it once
            # from the stored delivered reports; later seconds use rule memory.
            run = engine._download_run(connected_required=True)
            reset = engine._evidence_reset_sim_ms.get("NETWORK_THROUGHPUT_LOW")
            if reset is not None:
                run = [obs for obs in run if obs.source_sim_ms >= reset]
            if len(run) >= 2 and engine._rate_state(run) in ("none", "gaps"):
                engine._low_pattern_start_sim_ms = engine._compute_low_pattern_start(run)
        return engine

    # ------------------------------------------------------------- observation IO

    def _ingest_delivered_at(self, ordered: Sequence[ObservedSnapshot], now_sim_ms: int) -> None:
        for obs in ordered:
            if obs.delivered_sim_ms > now_sim_ms:
                break
            if obs.source_sequence in self._seen_delivery_sequences:
                continue
            self._seen_delivery_sequences.add(obs.source_sequence)
            if obs.source_sequence <= self._max_accepted_sequence:
                self._ignored_delivery_count += 1
                continue
            if obs.source_sim_ms < self._max_accepted_source_sim_ms:
                # A late, older report must never replace current state or reset freshness.
                self._ignored_delivery_count += 1
                continue
            self._accept(obs, now_sim_ms)

    def _accept(self, obs: ObservedSnapshot, now_sim_ms: int) -> None:
        previous = self._latest
        previous_heartbeat = self._latest_heartbeat
        first_after_stale_opened = self._stale_generation != self._last_accepted_stale_generation
        self._latest = obs
        self._accepted.append(obs)
        self._accepted_observation_count += 1
        self._max_accepted_sequence = obs.source_sequence
        self._max_accepted_source_sim_ms = obs.source_sim_ms

        source_gap = (
            previous is not None
            and obs.source_sim_ms - previous.source_sim_ms > self.policy.expected_heartbeat_ms
        )
        if source_gap:
            self._source_gap_sequences.add(obs.source_sequence)
        heartbeat_gap = (
            obs.heartbeat
            and previous_heartbeat is not None
            and obs.source_sim_ms - previous_heartbeat.source_sim_ms
            > self.policy.expected_heartbeat_ms
        )
        if heartbeat_gap:
            self._heartbeat_gap_sequences.add(obs.source_sequence)
        if obs.heartbeat:
            self._latest_heartbeat = obs
            self._last_heartbeat_delivered_sim_ms = obs.delivered_sim_ms

        # Retry increments are observed on every accepted report. A first report's
        # cumulative counter is a baseline, not an increment. An increment has
        # unknown timing if this is the first report after TELEMETRY_STALE opened,
        # or if this report's source time is more than the stale threshold after
        # the previous accepted report. Every other increment counts at delivery.
        source_jump_unknown = (
            previous is not None
            and obs.source_sim_ms - previous.source_sim_ms > self.policy.telemetry_stale_after_ms
        )
        if previous is not None and obs.retries > previous.retries:
            increment = obs.retries - previous.retries
            if not first_after_stale_opened and not source_jump_unknown:
                self._retry_events.extend([obs.delivered_sim_ms] * increment)
                self._retry_event_sequences.extend([obs.source_sequence] * increment)
                self._retry_event_source_sims.extend([obs.source_sim_ms] * increment)
        self._last_accepted_stale_generation = self._stale_generation

        stale = self._active("TELEMETRY_STALE")
        if stale is not None:
            if obs.terminal_report:
                return
            age = now_sim_ms - obs.source_sim_ms
            if obs.heartbeat and age < self.policy.telemetry_stale_after_ms:
                self._note_recovery_report(obs, now_sim_ms)
            elif obs.heartbeat:
                self._reset_recovery_count()
            return

        if self._fresh_epoch_start_sim_ms is None:
            self._fresh_epoch_start_sim_ms = obs.source_sim_ms
            self._fresh_epoch_start_delivered_sim_ms = obs.delivered_sim_ms

    def _note_recovery_report(self, obs: ObservedSnapshot, now_sim_ms: int) -> None:
        assert obs.heartbeat
        needed = self.policy.telemetry_recovery_samples
        spacing = self.policy.expected_heartbeat_ms
        if self._stale_recovery_count == 0:
            self._stale_recovery_count = 1
            self._stale_recovery_last_source_ms = obs.source_sim_ms
            self._stale_recovery_first_source_ms = obs.source_sim_ms
            self._stale_recovery_first_delivered_sim_ms = obs.delivered_sim_ms
        else:
            assert self._stale_recovery_last_source_ms is not None
            delta = obs.source_sim_ms - self._stale_recovery_last_source_ms
            if delta == spacing:
                self._stale_recovery_count += 1
                self._stale_recovery_last_source_ms = obs.source_sim_ms
            elif delta > spacing:
                self._stale_recovery_count = 1
                self._stale_recovery_last_source_ms = obs.source_sim_ms
                self._stale_recovery_first_source_ms = obs.source_sim_ms
                self._stale_recovery_first_delivered_sim_ms = obs.delivered_sim_ms
            elif delta < spacing:
                # A too-early heartbeat becomes the new first recovery heartbeat.
                self._stale_recovery_count = 1
                self._stale_recovery_last_source_ms = obs.source_sim_ms
                self._stale_recovery_first_source_ms = obs.source_sim_ms
                self._stale_recovery_first_delivered_sim_ms = obs.delivered_sim_ms

        age = now_sim_ms - obs.source_sim_ms
        if self._stale_recovery_count >= needed and age < self.policy.telemetry_stale_after_ms:
            stale = self._active("TELEMETRY_STALE")
            assert stale is not None
            choice = self._fresh_heartbeats(self._stale_recovery_count)
            self._recover(
                stale,
                now_sim_ms,
                reason="TWO_CONSECUTIVE_FRESH_REPORTS",
                compared_values={
                    "fresh_reports": self._stale_recovery_count,
                    "spacing_ms": spacing,
                    "last_report_sim_ms": obs.source_sim_ms,
                    **choice.selection,
                },
                sample_refs=choice.refs,
                apply_cooldown=False,
            )
            self._fresh_epoch_start_sim_ms = self._stale_recovery_first_source_ms
            self._fresh_epoch_start_delivered_sim_ms = self._stale_recovery_first_delivered_sim_ms
            self._heartbeat_gap_sequences.clear()
            self._source_gap_sequences.clear()
            self._reset_recovery_count()
            self._clear_pending_windows()

    def _reset_recovery_count(self) -> None:
        self._stale_recovery_count = 0
        self._stale_recovery_last_source_ms = None
        self._stale_recovery_first_source_ms = None
        self._stale_recovery_first_delivered_sim_ms = None

    # ------------------------------------------------------------ per-second ticks

    def _evaluate_tick(self, now: int, new_observations: Sequence[ObservedSnapshot] = ()) -> None:
        latest = self._latest

        stale_active = self._active("TELEMETRY_STALE") is not None
        latest_heartbeat = self._latest_heartbeat
        age = now if latest_heartbeat is None else now - latest_heartbeat.source_sim_ms
        stale_by_age = age >= self.policy.telemetry_stale_after_ms

        if latest is not None and latest.terminal_report:
            if not stale_active and not stale_by_age and new_observations:
                if len(new_observations) > 1:
                    # Reports delivered with a terminal report still count. None of
                    # these earlier reports may complete an elapsed duration because
                    # the terminal report is the last report of this tick.
                    self._evaluate_prefix_reports(
                        now,
                        list(new_observations[:-1]),
                        first_index=len(self._accepted) - len(new_observations),
                        complete_durations_on_last=False,
                    )
                # The terminal report itself may open/resume EXCESSIVE_RETRIES by
                # count. No duration may complete on it and no other rule is run.
                self._eval_retries(now, allow_duration=False)
            if latest.reported_stage is OtaStage.FAILED:
                self._handle_terminal_failure(now)
            elif latest.reported_stage is OtaStage.COMPLETED:
                self._handle_terminal_success(now)
            else:
                self._handle_terminal_cancelled(now)
            return

        if stale_active or stale_by_age:
            self._handle_unavailable(now, age)
            return

        if latest is None:
            return

        # While the next heartbeat is overdue and nothing was accepted this tick,
        # timers keep their prior state. A late heartbeat with no source gap resumes
        # them; a source gap resets them when that heartbeat is accepted below.
        if (
            not new_observations
            and self._last_heartbeat_delivered_sim_ms is not None
            and now - self._last_heartbeat_delivered_sim_ms >= self.policy.expected_heartbeat_ms
        ):
            return
        if self._fresh_epoch_start_sim_ms is None:
            self._fresh_epoch_start_sim_ms = latest.source_sim_ms
            self._fresh_epoch_start_delivered_sim_ms = latest.delivered_sim_ms

        if not new_observations:
            self._eval_non_stale(now)
            return

        self._evaluate_prefix_reports(
            now,
            list(new_observations),
            first_index=len(self._accepted) - len(new_observations),
            complete_durations_on_last=True,
        )

    def _evaluate_prefix_reports(
        self,
        now: int,
        observations: Sequence[ObservedSnapshot],
        *,
        first_index: int,
        complete_durations_on_last: bool,
    ) -> None:
        # Every accepted report counts, in source order, even when several arrive in
        # the same tick. Rules see only the accepted prefix ending at that report.
        # Elapsed durations may complete only on the last report of the tick.
        full_accepted = self._accepted
        full_latest = self._latest
        full_latest_heartbeat = self._latest_heartbeat
        full_retry_events = self._retry_events
        full_retry_event_sequences = self._retry_event_sequences
        full_retry_event_source_sims = self._retry_event_source_sims
        for offset, obs in enumerate(observations):
            if (
                obs.source_sequence in self._heartbeat_gap_sequences
                or obs.source_sequence in self._source_gap_sequences
            ):
                self._heartbeat_gap_sequences.discard(obs.source_sequence)
                self._source_gap_sequences.discard(obs.source_sequence)
                self._clear_pending_windows()
                self._retry_quiet_reset_sim_ms = obs.delivered_sim_ms
            self._accepted = full_accepted[: first_index + offset + 1]
            self._latest = obs
            self._latest_heartbeat = next(
                (item for item in reversed(self._accepted) if item.heartbeat), None
            )
            visible_events = sum(
                1 for sequence in full_retry_event_sequences if sequence <= obs.source_sequence
            )
            self._retry_events = full_retry_events[:visible_events]
            self._retry_event_sequences = full_retry_event_sequences[:visible_events]
            self._retry_event_source_sims = full_retry_event_source_sims[:visible_events]
            self._eval_non_stale(
                now,
                allow_duration=(complete_durations_on_last and offset == len(observations) - 1),
            )
        self._accepted = full_accepted
        self._latest = full_latest
        self._latest_heartbeat = full_latest_heartbeat
        self._retry_events = full_retry_events
        self._retry_event_sequences = full_retry_event_sequences
        self._retry_event_source_sims = full_retry_event_source_sims

    def _eval_non_stale(self, now: int, *, allow_duration: bool = True) -> None:
        self._eval_stall(now, allow_duration=allow_duration)
        self._eval_low(now, allow_duration=allow_duration)
        self._eval_mismatch(now, allow_duration=allow_duration)
        self._eval_retries(now, allow_duration=allow_duration)

    def _handle_unavailable(self, now: int, age: int) -> None:
        latest_heartbeat = self._latest_heartbeat
        latest_report = self._latest
        stale = self._active("TELEMETRY_STALE")
        if stale is None:
            onset = (0 if latest_heartbeat is None else latest_heartbeat.source_sim_ms) + (
                self.policy.telemetry_stale_after_ms
            )
            compared: dict[str, JsonScalar] = {
                "age_ms": max(0, age),
                "stale_after_ms": self.policy.telemetry_stale_after_ms,
                "expected_heartbeat_ms": self.policy.expected_heartbeat_ms,
                "last_report_sim_ms": (
                    None if latest_report is None else latest_report.source_sim_ms
                ),
                "last_reported_stage": (
                    None if latest_report is None else latest_report.reported_stage.value
                ),
            }
            stale = self._open_finding(
                "TELEMETRY_STALE",
                first_seen_sim_ms=onset,
                detected_sim_ms=now,
                now_sim_ms=now,
                compared_values=compared,
                sample_refs=(() if latest_report is None else (latest_report.source_sequence,)),
            )
            self._suspend_other_findings(stale, now)
            self._stale_generation += 1
            self._fresh_epoch_start_sim_ms = None
            self._fresh_epoch_start_delivered_sim_ms = None
            self._reset_recovery_count()
            self._clear_pending_windows()
            return

        # Still stale (or awaiting a second recovery report): publish no new claims.
        if latest_report is not None:
            refs = (latest_report.source_sequence,)
            compared = dict(stale.compared_values)
            compared["age_ms"] = max(0, age)
            compared["last_report_sim_ms"] = latest_report.source_sim_ms
            compared["last_reported_stage"] = latest_report.reported_stage.value
            stale = self._touch(stale, now, compared_values=compared, sample_refs=refs)
            self._store(stale)

    def _suspend_other_findings(self, stale: Finding, now: int) -> None:
        for code in _RULE_ORDER:
            if code == "TELEMETRY_STALE":
                continue
            other = self._active(code)
            if other is None or other.status is not FindingStatus.OPEN:
                continue
            compared_values = dict(other.compared_values)
            if code == "EXCESSIVE_RETRIES":
                # The suspension describes the window that ends at the suspension time,
                # not the last window that was still above threshold.
                compared_values = self._retry_values(self._retry_window_events(now)) | {
                    key: other.compared_values[key]
                    for key in SELECTION_KEYS
                    if key in other.compared_values
                }
            self._suspend(
                other,
                now,
                reason="TELEMETRY_STALE",
                compared_values=compared_values,
                sample_refs=other.sample_refs,
            )

    def _handle_terminal_failure(self, now: int) -> None:
        latest = self._latest
        assert latest is not None
        for code in _RULE_ORDER:
            finding = self._active(code)
            if finding is None:
                continue
            self._end_unresolved(
                finding,
                now,
                reason="CONFIRMED_FAILURE",
                compared_values={
                    "terminal_stage": latest.reported_stage.value,
                    "failure_code": (
                        latest.failure_code.value if latest.failure_code is not None else None
                    ),
                },
                sample_refs=(latest.source_sequence,),
            )
        # Policy 1.1.0 knows one terminal finding beyond the five running rules:
        # a delivered FAILED report whose failure code is VERIFICATION_FAILED.
        # It opens once, in the tick of that report, and is never closed.
        verification = latest.failure_code
        if (
            verification is not None
            and verification.value == "VERIFICATION_FAILED"
            and "VERIFICATION_FAILED" in self.policy.rules
            and self._active("VERIFICATION_FAILED") is None
        ):
            self._open_finding(
                "VERIFICATION_FAILED",
                first_seen_sim_ms=now,
                detected_sim_ms=now,
                now_sim_ms=now,
                compared_values={
                    "terminal_stage": latest.reported_stage.value,
                    "failure_code": verification.value,
                },
                sample_refs=(latest.source_sequence,),
            )
        self._clear_pending_windows()
        self._reset_recovery_count()

    def _handle_terminal_success(self, now: int) -> None:
        latest = self._latest
        assert latest is not None
        terminal_values: dict[str, JsonScalar] = {
            "terminal_stage": latest.reported_stage.value,
            "retained_bytes": latest.retained_bytes,
            "displayed_progress_pct": self._dec(latest.displayed_progress_pct),
        }
        sample_refs = (latest.source_sequence,)
        stale = self._active("TELEMETRY_STALE")
        if stale is not None:
            self._recover(
                stale,
                now,
                reason="VALID_TERMINAL_REPORT",
                compared_values=terminal_values,
                sample_refs=sample_refs,
                apply_cooldown=False,
            )
        if self._fresh_epoch_start_sim_ms is None:
            # A delivered terminal report is one full fresh snapshot. It starts the new
            # fresh epoch after a stale period, so it counts as one fresh valid sample.
            self._fresh_epoch_start_sim_ms = latest.source_sim_ms
            self._fresh_epoch_start_delivered_sim_ms = latest.delivered_sim_ms

        full_package = latest.retained_bytes >= latest.package_size_bytes
        if full_package:
            for code in ("DOWNLOAD_STALLED", "NETWORK_THROUGHPUT_LOW"):
                finding = self._active(code)
                if finding is not None:
                    self._recover(
                        finding,
                        now,
                        reason="CONFIRMED_TRANSFER_COMPLETION",
                        compared_values=terminal_values,
                        sample_refs=sample_refs,
                        apply_cooldown=False,
                    )

        mismatch = self._active("PROGRESS_REPORTING_MISMATCH")
        if (
            full_package
            and mismatch is not None
            and abs(latest.retained_progress_pct - latest.displayed_progress_pct)
            <= self.policy.progress_mismatch_clear_lte_pp
        ):
            self._recover(
                mismatch,
                now,
                reason="SYNCHRONIZED_TERMINAL_REPORT",
                compared_values=terminal_values,
                sample_refs=sample_refs,
                apply_cooldown=False,
            )
        self._clear_pending_windows()
        self._reset_recovery_count()

    def _handle_terminal_cancelled(self, now: int) -> None:
        latest = self._latest
        assert latest is not None
        for code in _RULE_ORDER:
            finding = self._active(code)
            if finding is None:
                continue
            self._end_unresolved(
                finding,
                now,
                reason="CANCELLED_TERMINAL_REPORT",
                compared_values={"terminal_stage": latest.reported_stage.value},
                sample_refs=(latest.source_sequence,),
            )
        self._clear_pending_windows()
        self._reset_recovery_count()

    # --------------------------------------------------------- rule: DOWNLOAD_STALLED

    def _eval_stall(self, now: int, *, allow_duration: bool = True) -> None:
        code = "DOWNLOAD_STALLED"
        latest = self._latest
        assert latest is not None
        active = self._active(code)
        run = self._download_run(connected_required=True)

        if (
            latest.reported_stage in _SUCCESS_PATH_AFTER_TRANSFER
            and latest.retained_bytes >= latest.package_size_bytes
        ):
            if active is not None:
                self._recover(
                    active,
                    now,
                    reason="TRANSFER_COMPLETED",
                    compared_values={
                        "retained_bytes": latest.retained_bytes,
                        "stage": latest.reported_stage.value,
                    },
                    sample_refs=(latest.source_sequence,),
                )
            self._clear_pending(code)
            return

        if active is not None and run and self._has_two_successive_increases(run):
            self._recover(
                active,
                now,
                reason="TWO_SUCCESSIVE_INCREASES",
                compared_values={
                    "retained_bytes": latest.retained_bytes,
                    "stage": latest.reported_stage.value,
                },
                sample_refs=tuple(obs.source_sequence for obs in run[-3:]),
            )
            self._clear_pending(code)
            return

        if active is not None and active.status is FindingStatus.OPEN:
            if latest.reported_stage is not OtaStage.DOWNLOADING or not latest.connected:
                reason = (
                    "NETWORK_DISCONNECTED"
                    if not latest.connected
                    else f"STAGE_{latest.reported_stage.value}"
                )
                self._suspend(
                    active,
                    now,
                    reason=reason,
                    compared_values={
                        "stage": latest.reported_stage.value,
                        "connected": latest.connected,
                        "retained_bytes": latest.retained_bytes,
                    },
                    sample_refs=(latest.source_sequence,),
                )
                self._clear_pending(code)
                return
            if run:
                unchanged = self._unchanged_since(run)
                choice = self._held_since(code, run, unchanged)
                self._store(
                    self._touch(
                        active,
                        now,
                        compared_values=self._stall_values(latest, now, unchanged)
                        | choice.selection,
                        sample_refs=choice.refs,
                    )
                )
                return

        if (
            active is not None
            and active.status is FindingStatus.SUSPENDED
            and not (
                latest.reported_stage is OtaStage.DOWNLOADING
                and latest.connected
                and latest.retained_bytes < latest.package_size_bytes
            )
        ):
            return

        if not (
            latest.reported_stage is OtaStage.DOWNLOADING
            and latest.connected
            and latest.retained_bytes < latest.package_size_bytes
        ):
            self._clear_pending(code)
            return
        if not run:
            self._clear_pending(code)
            return

        unchanged = self._unchanged_since(run)
        cooldown_until = self._cooldown_until.get(code, 0)
        # Evidence observed during a cooldown is kept: the cooldown only gates opening.
        # After a recovery the unchanged-bytes window counts only from that recovery.
        effective_start = max(unchanged, self._evidence_reset_sim_ms.get(code, 0))
        if active is not None and active.status is FindingStatus.SUSPENDED:
            pending = self._pending_start.get(code)
            if pending is None or pending < effective_start:
                self._pending_start[code] = effective_start
            pending = self._pending_start[code]
            if (
                allow_duration
                and now >= cooldown_until
                and now - pending >= self.policy.download_stalled_after_ms
            ):
                choice = self._held_since(code, run, pending)
                self._resume(
                    active,
                    now,
                    reason="FRESH_EVIDENCE_FULL_THRESHOLD",
                    compared_values=self._stall_values(latest, now, pending) | choice.selection,
                    sample_refs=choice.refs,
                )
                self._clear_pending(code)
            return

        pending = self._pending_start.get(code)
        if pending is None or pending < effective_start:
            pending = effective_start
            self._pending_start[code] = pending
        if (
            allow_duration
            and now >= cooldown_until
            and now - pending >= self.policy.download_stalled_after_ms
        ):
            choice = self._held_since(code, run, pending)
            finding = self._open_finding(
                code,
                first_seen_sim_ms=pending,
                detected_sim_ms=now,
                now_sim_ms=now,
                compared_values=self._stall_values(latest, now, pending) | choice.selection,
                sample_refs=choice.refs,
            )
            self._store(finding)
            self._clear_pending(code)

    def _stall_values(
        self, latest: ObservedSnapshot, now: int, unchanged_since: int
    ) -> dict[str, JsonScalar]:
        return {
            "retained_bytes": latest.retained_bytes,
            "retained_progress_pct": self._dec(latest.retained_progress_pct),
            "displayed_progress_pct": self._dec(latest.displayed_progress_pct),
            "unchanged_elapsed_ms": max(0, now - unchanged_since),
            "throughput_mbps": self._dec(latest.throughput_mbps),
            "connected": latest.connected,
            "stage": latest.reported_stage.value,
        }

    def _unchanged_since(self, run: Sequence[ObservedSnapshot]) -> int:
        unchanged = run[0].delivered_sim_ms
        for previous, current in itertools.pairwise(run):
            if current.retained_bytes != previous.retained_bytes:
                unchanged = current.delivered_sim_ms
        return unchanged

    @staticmethod
    def _has_two_successive_increases(run: Sequence[ObservedSnapshot]) -> bool:
        if len(run) < 3:
            return False
        a, b, c = run[-3], run[-2], run[-1]
        return b.retained_bytes > a.retained_bytes and c.retained_bytes > b.retained_bytes

    # ------------------------------------------------- rule: NETWORK_THROUGHPUT_LOW

    def _eval_low(self, now: int, *, allow_duration: bool = True) -> None:
        code = "NETWORK_THROUGHPUT_LOW"
        latest = self._latest
        assert latest is not None
        active = self._active(code)
        run = self._download_run(connected_required=True)
        evidence_reset = self._evidence_reset_sim_ms.get(code)
        if evidence_reset is not None:
            # A recovered occurrence starts a new evidence window. A complete trailing
            # window for the next occurrence may use only reports at or after recovery.
            run = [obs for obs in run if obs.source_sim_ms >= evidence_reset]
        if len(run) >= 2 and self._rate_state(run) in ("none", "gaps"):
            if self._low_pattern_start_sim_ms is None:
                self._low_pattern_start_sim_ms = self._compute_low_pattern_start(run)
        else:
            self._low_pattern_start_sim_ms = None

        if (
            latest.reported_stage in _SUCCESS_PATH_AFTER_TRANSFER
            and latest.retained_bytes >= latest.package_size_bytes
        ):
            if active is not None:
                self._recover(
                    active,
                    now,
                    reason="TRANSFER_COMPLETED",
                    compared_values={
                        "retained_bytes": latest.retained_bytes,
                        "stage": latest.reported_stage.value,
                    },
                    sample_refs=(latest.source_sequence,),
                )
            self._clear_pending(code)
            self._low_recovery_start = None
            return

        if active is not None and not (
            latest.reported_stage is OtaStage.DOWNLOADING and latest.connected
        ):
            if active.status is FindingStatus.OPEN:
                reason = (
                    "NETWORK_DISCONNECTED"
                    if not latest.connected
                    else f"STAGE_{latest.reported_stage.value}"
                )
                self._suspend(
                    active,
                    now,
                    reason=reason,
                    compared_values={
                        "stage": latest.reported_stage.value,
                        "connected": latest.connected,
                    },
                    sample_refs=(latest.source_sequence,),
                )
            self._clear_pending(code)
            self._low_recovery_start = None
            return

        window = self._throughput_window(run)
        if window is None:
            self._clear_pending(code)
            self._low_recovery_start = None
            return

        mean, refs, all_positive, latest_source = window
        recovery_threshold = self.policy.throughput_recovery_gte_mbps
        low_condition = all_positive and mean > 0 and mean < self.policy.throughput_low_lt_mbps
        if mean < recovery_threshold:
            # Good speed is not yet established, whatever the current status.
            self._low_recovery_start = None

        if active is not None and active.status is FindingStatus.OPEN:
            self._clear_pending(code)
            if mean >= recovery_threshold:
                if self._low_recovery_start is None:
                    self._low_recovery_start = now
                if (
                    allow_duration
                    and now - self._low_recovery_start
                    >= self.policy.throughput_recovery_sustained_ms
                ):
                    choice = self._rate_held_since(run, self._low_recovery_start)
                    self._recover(
                        active,
                        now,
                        reason="THROUGHPUT_RECOVERED",
                        compared_values=self._low_values(mean, refs, latest_source)
                        | choice.selection,
                        sample_refs=choice.refs,
                    )
                    self._low_recovery_start = None
            else:
                self._low_recovery_start = None
                if low_condition:
                    choice = self._low_support(run, now)
                    self._store(
                        self._touch(
                            active,
                            now,
                            compared_values=self._low_values(mean, refs, latest_source)
                            | choice.selection,
                            sample_refs=choice.refs,
                        )
                    )
            return

        if low_condition:
            pending = self._pending_start.get(code)
            if pending is None:
                pending = (
                    now
                    if active is not None and active.status is FindingStatus.SUSPENDED
                    else max(now, self._evidence_reset_sim_ms.get(code, 0))
                )
                self._pending_start[code] = pending
            if active is not None and active.status is FindingStatus.SUSPENDED:
                if allow_duration and now - pending >= self.policy.throughput_low_sustained_ms:
                    choice = self._rate_held_since(run, pending)
                    self._resume(
                        active,
                        now,
                        reason="FRESH_EVIDENCE_FULL_THRESHOLD",
                        compared_values=self._low_values(mean, refs, latest_source)
                        | choice.selection,
                        sample_refs=choice.refs,
                    )
                    self._clear_pending(code)
                return
            if (
                allow_duration
                and now >= self._cooldown_until.get(code, 0)
                and now - pending >= self.policy.throughput_low_sustained_ms
            ):
                choice = self._rate_held_since(run, pending)
                finding = self._open_finding(
                    code,
                    first_seen_sim_ms=pending,
                    detected_sim_ms=now,
                    now_sim_ms=now,
                    compared_values=self._low_values(mean, refs, latest_source) | choice.selection,
                    sample_refs=choice.refs,
                )
                self._store(finding)
                self._clear_pending(code)
            return

        self._clear_pending(code)
        if active is not None and active.status is FindingStatus.SUSPENDED:
            if mean >= recovery_threshold:
                if self._low_recovery_start is None:
                    self._low_recovery_start = now
                if (
                    allow_duration
                    and now - self._low_recovery_start
                    >= self.policy.throughput_recovery_sustained_ms
                ):
                    # Latest window includes both old and fresh evidence; require the
                    # recovery timer, which starts only after fresh data is available.
                    choice = self._rate_held_since(run, self._low_recovery_start)
                    self._recover(
                        active,
                        now,
                        reason="THROUGHPUT_RECOVERED",
                        compared_values=self._low_values(mean, refs, latest_source)
                        | choice.selection,
                        sample_refs=choice.refs,
                    )
                    self._low_recovery_start = None
            else:
                self._low_recovery_start = None

    def _throughput_window(
        self, run: Sequence[ObservedSnapshot]
    ) -> tuple[Decimal, tuple[int, ...], bool, int] | None:
        if not run:
            return None
        latest = run[-1]
        window_ms = self.policy.throughput_low_window_ms
        target_ms = latest.source_sim_ms - window_ms
        if target_ms < 0:
            return None
        start_index: int | None = None
        for index, obs in enumerate(run):
            if obs.source_sim_ms <= target_ms:
                start_index = index
            else:
                break
        if start_index is None:
            return None
        segment = run[start_index:]
        span_ms = segment[-1].source_sim_ms - segment[0].source_sim_ms
        if span_ms < window_ms:
            return None
        deltas = [
            current.retained_bytes - previous.retained_bytes
            for previous, current in itertools.pairwise(segment)
        ]
        if not deltas:
            return None
        total = sum(deltas)
        mean = Decimal(total) * Decimal(8) * Decimal(1000) / (Decimal(span_ms) * Decimal(1_000_000))
        return (
            mean,
            tuple(obs.source_sequence for obs in segment),
            all(d > 0 for d in deltas),
            latest.source_sim_ms,
        )

    def _low_values(
        self, mean: Decimal, refs: Sequence[int], latest_source_ms: int
    ) -> dict[str, JsonScalar]:
        return {
            "mean_mbps": self._dec(mean, places=3),
            "window_ms": self.policy.throughput_low_window_ms,
            "window_end_report_sim_ms": latest_source_ms,
            "sample_count": len(refs),
        }

    # ----------------------------------------- rule: PROGRESS_REPORTING_MISMATCH

    def _eval_mismatch(self, now: int, *, allow_duration: bool = True) -> None:
        code = "PROGRESS_REPORTING_MISMATCH"
        latest = self._latest
        assert latest is not None
        active = self._active(code)
        run = self._download_run(connected_required=False)

        gap = latest.retained_progress_pct - latest.displayed_progress_pct
        progressing = bool(run and len(run) >= 2 and latest.retained_bytes > run[-2].retained_bytes)
        qualifies = bool(run) and gap > self.policy.progress_mismatch_gt_pp and progressing
        clearable = abs(gap) <= self.policy.progress_mismatch_clear_lte_pp
        compared = self._mismatch_values(gap, latest, now, progressing=progressing)

        if active is not None and active.status is FindingStatus.OPEN:
            self._clear_pending(code)
            if clearable:
                if self._mismatch_clear_start is None:
                    self._mismatch_clear_start = now
                if (
                    allow_duration
                    and now - self._mismatch_clear_start
                    >= self.policy.progress_mismatch_clear_sustained_ms
                ):
                    choice = self._together_since(self._mismatch_clear_start)
                    self._recover(
                        active,
                        now,
                        reason="PROGRESS_REPORTING_RECOVERED",
                        compared_values=compared | choice.selection,
                        sample_refs=choice.refs,
                    )
                    self._mismatch_clear_start = None
                return
            self._mismatch_clear_start = None
            if qualifies:
                choice = self._behind_since(run)
                self._store(
                    self._touch(
                        active,
                        now,
                        compared_values=compared | choice.selection,
                        sample_refs=choice.refs,
                    )
                )
            return

        if active is not None and active.status is FindingStatus.SUSPENDED:
            if clearable:
                self._clear_pending(code)
                if self._mismatch_clear_start is None:
                    self._mismatch_clear_start = now
                if (
                    allow_duration
                    and now - self._mismatch_clear_start
                    >= self.policy.progress_mismatch_clear_sustained_ms
                ):
                    choice = self._together_since(self._mismatch_clear_start)
                    self._recover(
                        active,
                        now,
                        reason="PROGRESS_REPORTING_RECOVERED",
                        compared_values=compared | choice.selection,
                        sample_refs=choice.refs,
                    )
                    self._mismatch_clear_start = None
                return
            self._mismatch_clear_start = None
            if qualifies:
                pending = self._pending_start.get(code)
                if pending is None:
                    pending = now
                    self._pending_start[code] = pending
                if allow_duration and now - pending >= self.policy.progress_mismatch_sustained_ms:
                    choice = self._behind_since(run, pending)
                    self._resume(
                        active,
                        now,
                        reason="FRESH_EVIDENCE_FULL_THRESHOLD",
                        compared_values=compared | choice.selection,
                        sample_refs=choice.refs,
                    )
                    self._clear_pending(code)
            else:
                self._clear_pending(code)
            return

        if not qualifies:
            self._clear_pending(code)
            self._mismatch_clear_start = None
            return
        cooldown_until = self._cooldown_until.get(code, 0)
        pending = self._pending_start.get(code)
        if pending is None:
            pending = max(now, self._evidence_reset_sim_ms.get(code, 0))
            self._pending_start[code] = pending
        if (
            allow_duration
            and now >= cooldown_until
            and now - pending >= self.policy.progress_mismatch_sustained_ms
        ):
            choice = self._behind_since(run, pending)
            finding = self._open_finding(
                code,
                first_seen_sim_ms=pending,
                detected_sim_ms=now,
                now_sim_ms=now,
                compared_values=compared | choice.selection,
                sample_refs=choice.refs,
            )
            self._store(finding)
            self._clear_pending(code)

    def _mismatch_values(
        self,
        gap: Decimal,
        latest: ObservedSnapshot,
        now: int,
        *,
        progressing: bool,
    ) -> dict[str, JsonScalar]:
        return {
            "retained_progress_pct": self._dec(latest.retained_progress_pct),
            "displayed_progress_pct": self._dec(latest.displayed_progress_pct),
            "gap_pp": self._dec(gap),
            "throughput_mbps": self._dec(latest.throughput_mbps),
            "continuing_progress": progressing,
            "sim_ms": now,
        }

    # ---------------------------------------------------------- rule: EXCESSIVE_RETRIES

    def _eval_retries(self, now: int, *, allow_duration: bool = True) -> None:
        code = "EXCESSIVE_RETRIES"
        latest = self._latest
        assert latest is not None
        active = self._active(code)
        epoch = self._fresh_epoch_start_sim_ms or 0
        events = self._retry_window_events(now)
        over = len(events) > self.policy.excessive_retries_gt
        fresh_pairs = [
            (event_ms, sequence)
            for event_ms, sequence, source_ms in zip(
                self._retry_events,
                self._retry_event_sequences,
                self._retry_event_source_sims,
                strict=True,
            )
            if source_ms >= epoch
            and event_ms >= self._evidence_reset_sim_ms.get(code, 0)
            and event_ms <= now
        ]
        last_retry = max((event_ms for event_ms, _ in fresh_pairs), default=None)
        last_retry_sequence = max((sequence for _, sequence in fresh_pairs), default=None)
        quiet_candidates = [self._fresh_epoch_start_delivered_sim_ms or epoch]
        if last_retry is not None:
            quiet_candidates.append(last_retry)
        if self._retry_quiet_reset_sim_ms is not None:
            quiet_candidates.append(self._retry_quiet_reset_sim_ms)
        quiet_anchor = max(quiet_candidates)
        quiet = now - quiet_anchor >= self.policy.excessive_retries_clear_quiet_ms
        progress_resumed = quiet and self._progress_resumed_after(last_retry_sequence)

        if active is not None and active.status is FindingStatus.OPEN:
            if allow_duration and progress_resumed:
                choice = self._quiet_since(quiet_anchor, last_retry_sequence)
                self._recover(
                    active,
                    now,
                    reason="RETRY_ACTIVITY_QUIET_AND_PROGRESS_RESUMED",
                    compared_values=self._retry_values(events) | choice.selection,
                    sample_refs=choice.refs,
                )
            elif over:
                choice = self._retries_counted(now)
                self._store(
                    self._touch(
                        active,
                        now,
                        compared_values=self._retry_values(events) | choice.selection,
                        sample_refs=choice.refs,
                    )
                )
            return

        if active is not None and active.status is FindingStatus.SUSPENDED:
            if over:
                choice = self._retries_counted(now)
                self._resume(
                    active,
                    now,
                    reason="FRESH_RETRY_WINDOW",
                    compared_values=self._retry_values(events) | choice.selection,
                    sample_refs=choice.refs,
                )
            elif allow_duration and progress_resumed:
                choice = self._quiet_since(quiet_anchor, last_retry_sequence)
                self._recover(
                    active,
                    now,
                    reason="RETRY_ACTIVITY_QUIET_AND_PROGRESS_RESUMED",
                    compared_values=self._retry_values(events) | choice.selection,
                    sample_refs=choice.refs,
                )
            return

        cooldown_until = self._cooldown_until.get(code, 0)
        if now < cooldown_until or not over:
            self._clear_pending(code)
            return
        # The sixth retry after the recovery is the start of the supporting evidence.
        first_seen_sim_ms = events[self.policy.excessive_retries_gt]
        choice = self._retries_counted(now)
        finding = self._open_finding(
            code,
            first_seen_sim_ms=first_seen_sim_ms,
            detected_sim_ms=now,
            now_sim_ms=now,
            compared_values=self._retry_values(events) | choice.selection,
            sample_refs=choice.refs,
        )
        self._store(finding)
        self._clear_pending(code)

    def _retry_window_events(self, now: int) -> list[int]:
        """Counted retry delivery times inside the trailing window at ``now``."""

        return [event_ms for event_ms, _ in self._retry_window(now)]

    def _retry_window(self, now: int) -> list[tuple[int, int]]:
        """Delivery time and report number of each retry inside the trailing window.

        Freshness after a stale recovery compares the retry carrier's SOURCE time with
        the source time of the first recovery heartbeat. Event/window times and the
        quiet interval still use delivery/evaluation time. A recovered occurrence
        starts a new evidence window at its recovery time.
        """

        epoch = self._fresh_epoch_start_sim_ms or 0
        floor = self._evidence_reset_sim_ms.get("EXCESSIVE_RETRIES", 0)
        window_start = now - self.policy.excessive_retries_window_ms
        return [
            (event_ms, sequence)
            for event_ms, sequence, source_ms in zip(
                self._retry_events,
                self._retry_event_sequences,
                self._retry_event_source_sims,
                strict=True,
            )
            if source_ms >= epoch and event_ms >= floor and window_start < event_ms <= now
        ]

    def _progress_resumed_after(self, retry_sequence: int | None) -> bool:
        epoch = self._fresh_epoch_start_sim_ms
        if epoch is None:
            return False
        eligible = [
            obs
            for obs in self._accepted
            if obs.source_sim_ms >= epoch
            and (retry_sequence is None or obs.source_sequence >= retry_sequence)
        ]
        return any(
            current.retained_bytes > previous.retained_bytes
            for previous, current in itertools.pairwise(eligible)
        )

    def _retry_values(self, events: Sequence[int]) -> dict[str, JsonScalar]:
        return {
            "retries_in_window": len(events),
            "window_ms": self.policy.excessive_retries_window_ms,
            "threshold_gt": self.policy.excessive_retries_gt,
        }

    # ----------------------------------------------------------- evidence access

    def _download_run(self, *, connected_required: bool) -> list[ObservedSnapshot]:
        if self._fresh_epoch_start_sim_ms is None:
            return []
        epoch = self._fresh_epoch_start_sim_ms
        run_reversed: list[ObservedSnapshot] = []
        following: ObservedSnapshot | None = None
        following_heartbeat: ObservedSnapshot | None = None
        for obs in reversed(self._accepted):
            if obs.source_sim_ms < epoch:
                break
            if obs.reported_stage is not OtaStage.DOWNLOADING:
                break
            if connected_required and not obs.connected:
                break
            if (
                following is not None
                and following.source_sim_ms - obs.source_sim_ms > self.policy.expected_heartbeat_ms
            ):
                break
            if obs.heartbeat:
                if (
                    following_heartbeat is not None
                    and following_heartbeat.source_sim_ms - obs.source_sim_ms
                    > self.policy.expected_heartbeat_ms
                ):
                    break
                following_heartbeat = obs
            run_reversed.append(obs)
            following = obs
        run_reversed.reverse()
        return run_reversed

    # --------------------------------------------- the reports that carry a finding

    def _since_recovery(
        self, code: str, reports: Sequence[ObservedSnapshot]
    ) -> Sequence[ObservedSnapshot]:
        """Leave out what was before the last recovery of this rule.

        The report that was in force at the recovery stays: the new window begins with it.
        """

        recovered = self._evidence_reset_sim_ms.get(code)
        return reports if recovered is None else reports[in_force(reports, recovered) :]

    def _held_since(self, code: str, run: Sequence[ObservedSnapshot], begin_ms: int) -> Choice:
        """The reports since a condition of the download began, and the one before."""

        reports = self._since_recovery(code, run)
        return held_since(reports, in_force(reports, begin_ms), self.policy.evidence_sample_limit)

    def _behind_since(self, run: Sequence[ObservedSnapshot], begin_ms: int | None = None) -> Choice:
        """The reports since the display is behind growing bytes, and the one before.

        Without ``begin_ms`` the unbroken time until now counts. With it, the time that
        began in the second that ends there; more than one report can arrive in a second.
        """

        reports = self._since_recovery("PROGRESS_REPORTING_MISMATCH", run)
        place = len(reports) - 1 if begin_ms is None else in_force(reports, begin_ms)
        earliest = 0 if begin_ms is None else begin_ms - _EVALUATION_STEP_MS + 1
        limit_pp = self.policy.progress_mismatch_gt_pp
        while place > 1:
            earlier, before = reports[place - 1], reports[place - 2]
            if (
                earlier.delivered_sim_ms < earliest
                or earlier.retained_bytes <= before.retained_bytes
                or earlier.retained_progress_pct - earlier.displayed_progress_pct <= limit_pp
            ):
                break
            place -= 1
        return held_since(reports, place, self.policy.evidence_sample_limit)

    def _together_since(self, begin_ms: int) -> Choice:
        """The reports since the display and the received bytes agree again."""

        window = self._accepted[in_force(self._accepted, begin_ms) :]
        return choose(window, (len(window) - 1, 0), self.policy.evidence_sample_limit)

    def _rate_held_since(self, run: Sequence[ObservedSnapshot], begin_ms: int) -> Choice:
        return rate_held_since(
            run,
            in_force(run, begin_ms),
            self.policy.throughput_low_window_ms,
            self.policy.evidence_sample_limit,
        )

    def _low_support(self, run: Sequence[ObservedSnapshot], now: int) -> Choice:
        """The newest reports that show a low rate for the full time, or as long as it lasts."""

        def low(start: int, end: int) -> bool:
            bits = (run[end].retained_bytes - run[start].retained_bytes) * 8
            span_ms = run[end].source_sim_ms - run[start].source_sim_ms
            steps = itertools.pairwise(run[start : end + 1])
            return Decimal(bits) < self.policy.throughput_low_lt_mbps * span_ms * 1000 and all(
                b.retained_bytes > a.retained_bytes for a, b in steps
            )

        width = self.policy.throughput_low_window_ms
        begin = rate_begin(run, width, self.policy.throughput_low_sustained_ms, now, low)
        return rate_held_since(run, begin, width, self.policy.evidence_sample_limit)

    def _place_of(self, sequence: int) -> int:
        return bisect_left(self._accepted, sequence, key=lambda obs: obs.source_sequence)

    def _retries_counted(self, now: int) -> Choice:
        risen = sorted({sequence for _, sequence in self._retry_window(now)})
        return retries_counted(
            self._accepted,
            [self._place_of(sequence) for sequence in risen],
            self.policy.excessive_retries_gt,
            self.policy.evidence_sample_limit,
        )

    def _quiet_since(self, anchor_ms: int, retry_sequence: int | None) -> Choice:
        """Reports since the last retry or break, and two that show that bytes came again."""

        reports = self._accepted
        begin = in_force(reports, anchor_ms)

        def moved_after(place: int) -> int | None:
            pairs = range(place + 1, len(reports))
            return next(
                (i for i in pairs if reports[i].retained_bytes > reports[i - 1].retained_bytes),
                None,
            )

        moved = moved_after(begin)
        if moved is None:
            # The bytes came between the last retry and a later break; the rule counts them.
            epoch = self._fresh_epoch_start_sim_ms or 0
            start = bisect_left(reports, epoch, key=lambda obs: obs.source_sim_ms)
            if retry_sequence is not None:
                start = max(start, self._place_of(retry_sequence))
            moved = moved_after(start)
        return quiet_since(reports, begin, moved, self.policy.evidence_sample_limit)

    def _fresh_heartbeats(self, count: int) -> Choice:
        """The consecutive heartbeats that ended a silence."""

        places = [i for i, obs in enumerate(self._accepted) if obs.heartbeat][-count:]
        window = self._accepted[places[0] :]
        needed = [place - places[0] for place in reversed(places)]
        return choose(window, needed, self.policy.evidence_sample_limit)

    @staticmethod
    def _dec(value: Decimal, places: int = 3) -> str:
        quant = Decimal(1).scaleb(-places)
        return str(value.quantize(quant))

    # --------------------------------------------------------------- lifecycle

    def _active(self, code: str) -> Finding | None:
        occurrence_id = self._active_occurrence.get(code)
        return self._findings.get(occurrence_id) if occurrence_id is not None else None

    def _store(self, finding: Finding) -> None:
        self._findings[finding.occurrence_id] = finding
        if finding.status in {FindingStatus.OPEN, FindingStatus.SUSPENDED}:
            self._active_occurrence[finding.code] = finding.occurrence_id
        elif self._active_occurrence.get(finding.code) == finding.occurrence_id:
            del self._active_occurrence[finding.code]

    def _new_occurrence_id(self, code: str, first_seen_sim_ms: int) -> str:
        count = self._occurrence_counts.get(code, 0) + 1
        self._occurrence_counts[code] = count
        digest = hashlib.sha256(
            f"{code}|{_SCOPE}|{count}|{first_seen_sim_ms}".encode()
        ).hexdigest()[:20]
        return f"occ_{digest}"

    def _threshold_text(self, code: str) -> str:
        p = self.policy
        if code == "TELEMETRY_STALE":
            return (
                f"no heartbeat for >= {p.telemetry_stale_after_ms} ms "
                f"({p.telemetry_stale_after_heartbeats} expected heartbeat intervals of "
                f"{p.expected_heartbeat_ms} ms)"
            )
        if code == "DOWNLOAD_STALLED":
            return (
                f"retained bytes unchanged for >= {p.download_stalled_after_ms} ms while "
                "fresh, connected and DOWNLOADING"
            )
        if code == "NETWORK_THROUGHPUT_LOW":
            return (
                f"complete {p.throughput_low_window_ms} ms mean payload rate with "
                f"0 < mean < {p.throughput_low_lt_mbps} Mbps sustained for >= "
                f"{p.throughput_low_sustained_ms} ms"
            )
        if code == "PROGRESS_REPORTING_MISMATCH":
            return (
                f"retained progress minus displayed progress > {p.progress_mismatch_gt_pp} "
                f"percentage points sustained for >= {p.progress_mismatch_sustained_ms} ms "
                "with continuing progress"
            )
        if code == "EXCESSIVE_RETRIES":
            return (
                f"more than {p.excessive_retries_gt} retries in trailing "
                f"{p.excessive_retries_window_ms} ms"
            )
        if code == "VERIFICATION_FAILED":
            return "the delivered final report says FAILED with failure code VERIFICATION_FAILED"
        raise KeyError(code)

    def _open_finding(
        self,
        code: str,
        *,
        first_seen_sim_ms: int,
        detected_sim_ms: int,
        now_sim_ms: int,
        compared_values: dict[str, JsonScalar],
        sample_refs: tuple[int, ...],
    ) -> Finding:
        definition = self.policy.rule(code)
        occurrence_id = self._new_occurrence_id(code, first_seen_sim_ms)
        threshold = self._threshold_text(code)
        evidence = FindingEvidence(
            phase=DiagnosticEventType.FINDING_OPENED,
            sim_ms=detected_sim_ms,
            sample_refs=sample_refs,
            compared_values=compared_values,
            threshold=threshold,
        )
        finding = Finding(
            occurrence_id=occurrence_id,
            code=code,
            scope=_SCOPE,
            classification=definition.classification,
            severity=definition.severity,
            evidence_grade=definition.evidence_grade,
            status=FindingStatus.OPEN,
            first_seen_sim_ms=first_seen_sim_ms,
            detected_sim_ms=detected_sim_ms,
            last_seen_sim_ms=now_sim_ms,
            sample_refs=sample_refs,
            compared_values=compared_values,
            threshold=threshold,
            suggested_next_check=definition.suggested_next_check,
            uncertainty=definition.uncertainty,
            policy_version=self.policy.version,
            policy_hash=self.policy.policy_hash,
            evidence_history=(evidence,),
        )
        self._store(finding)
        self._emit(
            DiagnosticEventType.FINDING_OPENED,
            finding,
            now_sim_ms,
            evidence,
        )
        self._pending_start.pop(code, None)
        return finding

    def _touch(
        self,
        finding: Finding,
        now: int,
        *,
        compared_values: dict[str, JsonScalar],
        sample_refs: tuple[int, ...],
    ) -> Finding:
        return finding.model_copy(
            update={
                "last_seen_sim_ms": max(finding.last_seen_sim_ms, now),
                "compared_values": compared_values,
                "sample_refs": sample_refs,
            }
        )

    def _suspend(
        self,
        finding: Finding,
        now: int,
        *,
        reason: str,
        compared_values: dict[str, JsonScalar],
        sample_refs: tuple[int, ...],
    ) -> Finding:
        evidence = FindingEvidence(
            phase=DiagnosticEventType.FINDING_SUSPENDED,
            sim_ms=now,
            sample_refs=sample_refs,
            compared_values=compared_values,
            threshold=finding.threshold,
            reason=reason,
        )
        updated = finding.model_copy(
            update={
                "status": FindingStatus.SUSPENDED,
                "status_reason": reason,
                "sample_refs": sample_refs,
                "compared_values": compared_values,
                "evidence_history": (*finding.evidence_history, evidence),
            }
        )
        self._store(updated)
        self._emit(DiagnosticEventType.FINDING_SUSPENDED, updated, now, evidence)
        return updated

    def _resume(
        self,
        finding: Finding,
        now: int,
        *,
        reason: str,
        compared_values: dict[str, JsonScalar],
        sample_refs: tuple[int, ...],
    ) -> Finding:
        evidence = FindingEvidence(
            phase=DiagnosticEventType.FINDING_RESUMED,
            sim_ms=now,
            sample_refs=sample_refs,
            compared_values=compared_values,
            threshold=finding.threshold,
            reason=reason,
        )
        updated = finding.model_copy(
            update={
                "status": FindingStatus.OPEN,
                "status_reason": None,
                "last_seen_sim_ms": now,
                "sample_refs": sample_refs,
                "compared_values": compared_values,
                "evidence_history": (*finding.evidence_history, evidence),
            }
        )
        self._store(updated)
        self._emit(DiagnosticEventType.FINDING_RESUMED, updated, now, evidence)
        return updated

    def _recover(
        self,
        finding: Finding,
        now: int,
        *,
        reason: str,
        compared_values: dict[str, JsonScalar],
        sample_refs: tuple[int, ...],
        apply_cooldown: bool = True,
    ) -> Finding:
        evidence = FindingEvidence(
            phase=DiagnosticEventType.FINDING_RECOVERED,
            sim_ms=now,
            sample_refs=sample_refs,
            compared_values=compared_values,
            threshold=finding.threshold,
            reason=reason,
        )
        updated = finding.model_copy(
            update={
                "status": FindingStatus.RESOLVED,
                "status_reason": None,
                "resolved_sim_ms": now,
                "resolution": Resolution.RECOVERED,
                "last_seen_sim_ms": max(finding.last_seen_sim_ms, now),
                "sample_refs": sample_refs,
                "compared_values": compared_values,
                "evidence_history": (*finding.evidence_history, evidence),
            }
        )
        self._store(updated)
        if apply_cooldown:
            self._cooldown_until[finding.code] = now + self.policy.finding_cooldown_ms
            # Evidence for the next occurrence counts only from this recovery time.
            self._evidence_reset_sim_ms[finding.code] = now
        self._pending_start.pop(finding.code, None)
        self._emit(DiagnosticEventType.FINDING_RECOVERED, updated, now, evidence)
        return updated

    def _end_unresolved(
        self,
        finding: Finding,
        now: int,
        *,
        reason: str,
        compared_values: dict[str, JsonScalar],
        sample_refs: tuple[int, ...],
    ) -> Finding:
        evidence = FindingEvidence(
            phase=DiagnosticEventType.FINDING_ENDED_UNRESOLVED,
            sim_ms=now,
            sample_refs=sample_refs,
            compared_values=compared_values,
            threshold=finding.threshold,
            reason=reason,
        )
        updated = finding.model_copy(
            update={
                "status": FindingStatus.ENDED_UNRESOLVED,
                "status_reason": None,
                "resolved_sim_ms": now,
                "resolution": Resolution.ENDED_UNRESOLVED,
                "last_seen_sim_ms": max(finding.last_seen_sim_ms, now),
                "sample_refs": sample_refs,
                "compared_values": compared_values,
                "evidence_history": (*finding.evidence_history, evidence),
            }
        )
        self._store(updated)
        self._pending_start.pop(finding.code, None)
        self._emit(DiagnosticEventType.FINDING_ENDED_UNRESOLVED, updated, now, evidence)
        return updated

    def _emit(
        self,
        event_type: DiagnosticEventType,
        finding: Finding,
        now: int,
        evidence: FindingEvidence,
    ) -> None:
        self._events.append(
            DiagnosticEvent(
                event_index=len(self._events),
                event_type=event_type,
                sim_ms=now,
                code=finding.code,
                occurrence_id=finding.occurrence_id,
                status_after=finding.status,
                evidence=evidence,
            )
        )

    # --------------------------------------------------------------- result model

    def _clear_pending(self, code: str) -> None:
        self._pending_start.pop(code, None)

    def _clear_pending_windows(self) -> None:
        self._pending_start.clear()
        self._low_recovery_start = None
        self._mismatch_clear_start = None

    # ------------------------------------------------------- assessment

    def _retry_counter_rise(self, now: int) -> int:
        """Vehicle retry counter rise in the trailing 600 s, gaps included.

        The rule's own retry events deliberately omit increments whose timing
        is unknown.  This check is about the reported counter itself, so it
        compares the latest counter with the last report at or before the
        window start, exactly as the delivered reports show it.
        """

        if not self._accepted or self._latest is None:
            return 0
        cutoff = now - self.policy.excessive_retries_window_ms
        base = self._accepted[0]
        for obs in reversed(self._accepted):
            if obs.delivered_sim_ms <= cutoff:
                base = obs
                break
        return max(0, self._latest.retries - base.retries)

    def _rate_state(self, run: Sequence[ObservedSnapshot]) -> str:
        """The rate pattern of a report run: short/none/low/gaps/ok."""

        window = self._throughput_window(run)
        if window is None:
            return "short"
        mean, _, all_positive, _ = window
        if mean <= 0:
            return "none"
        if mean < self.policy.throughput_low_lt_mbps:
            return "low" if all_positive else "gaps"
        return "ok"

    def _compute_low_pattern_start(self, run: Sequence[ObservedSnapshot]) -> int | None:
        """Delivered time from which the trailing none/gaps pattern is counted.

        Walk back while the short trailing window is still none/gaps; the report
        just after that prefix starts the 120 s clock.  Called only when the
        pattern begins (or once to rebuild an old checkpoint); the result is
        remembered in rule memory so later seconds do not read the history again.
        """

        if len(run) < 2 or self._rate_state(run) not in ("none", "gaps"):
            return None
        window = self.policy.throughput_low_window_ms
        low = self.policy.throughput_low_lt_mbps
        sources = [obs.source_sim_ms for obs in run]
        retained = [obs.retained_bytes for obs in run]

        def state(prefix_len: int) -> str:
            latest = prefix_len - 1
            target = sources[latest] - window
            if target < 0:
                return "short"
            start = bisect_right(sources, target, 0, prefix_len) - 1
            if start < 0:
                return "short"
            span = sources[latest] - sources[start]
            if span < window:
                return "short"
            total = retained[latest] - retained[start]
            mean = (
                Decimal(total) * Decimal(8) * Decimal(1000) / (Decimal(span) * Decimal(1_000_000))
            )
            if mean <= 0:
                return "none"
            if mean < low:
                all_positive = all(
                    retained[i] > retained[i - 1] for i in range(start + 1, latest + 1)
                )
                return "low" if all_positive else "gaps"
            return "ok"

        # Each trailing 30 s window is looked up directly instead of rebuilding the
        # whole prefix.  A long zero-bandwidth run is otherwise quadratic on every
        # tick.
        index = len(run)
        while index > 1 and state(index) in ("none", "gaps"):
            index -= 1
        return run[index].delivered_sim_ms

    def _check_text(
        self,
        code: str,
        result: str,
        reason_code: str,
        *,
        stage: str | None = None,
    ) -> str:
        p = self.policy
        where = f"this stage ({stage})" if stage is not None else "this stage"
        if result == "UNAVAILABLE" and reason_code in ("NO_REPORT_YET", "REPORTS_STALE"):
            return (
                "No report has been received yet."
                if reason_code == "NO_REPORT_YET"
                else "There are no current reports."
            )
        if result == "NOT_APPLICABLE" and reason_code == "RUN_ENDED":
            return "The vehicle sent its final report."
        if code == "TELEMETRY_STALE":
            return {
                ("FAILED", "FINDING_OPEN"): (
                    "No current reports: the report age is at or above the telemetry stale limit."
                ),
                ("PASSED", "CONDITION_FALSE"): "Reports arrive in time.",
                ("UNAVAILABLE", "NO_REPORT_YET"): "No report has been received yet.",
                ("UNAVAILABLE", "REPORTS_STALE"): "There are no current reports.",
            }[(result, reason_code)]
        if code == "EXCESSIVE_RETRIES":
            limit = p.excessive_retries_gt
            window_s = p.excessive_retries_window_ms // 1000
            return {
                ("FAILED", "FINDING_OPEN"): (
                    f"More than {limit} retries were counted in the last {window_s} s."
                ),
                ("PASSED", "CONDITION_FALSE"): (
                    f"At most {limit} retries were counted in the last {window_s} s."
                ),
                ("NOT_COMPLETED", "RETRIES_PARTLY_UNSEEN"): (
                    f"The retry counter rose by more than {limit} in the last "
                    f"{window_s} s, partly while no reports arrived."
                ),
            }[(result, reason_code)]
        if code == "DOWNLOAD_STALLED":
            return {
                ("FAILED", "FINDING_OPEN"): (
                    f"No new bytes were reported for {p.download_stalled_after_ms // 1000} s "
                    "while the download was connected."
                ),
                ("PASSED", "CONDITION_FALSE"): "The last report brought new bytes.",
                ("PENDING", "CONDITION_HOLDS"): (
                    "No new bytes have been reported since the start of this window."
                ),
                ("NOT_COMPLETED", "FIRST_REPORT_AFTER_GAP"): (
                    "One more report is needed to compare the bytes."
                ),
                ("NOT_COMPLETED", "BYTES_FELL"): (
                    "The received bytes fell. The window starts again."
                ),
                ("UNAVAILABLE", "NOT_CONNECTED"): "The vehicle reports no connection.",
                ("NOT_APPLICABLE", "PACKAGE_COMPLETE"): "All bytes have been received.",
                ("NOT_APPLICABLE", "OTHER_STAGE"): (
                    f"This check belongs to the download, not to {where}."
                ),
                ("NOT_APPLICABLE", "RUN_ENDED"): "The vehicle sent its final report.",
            }[(result, reason_code)]
        if code == "NETWORK_THROUGHPUT_LOW":
            window_s = p.throughput_low_window_ms // 1000
            sustained_s = p.throughput_low_sustained_ms // 1000
            limit = p.throughput_low_lt_mbps
            return {
                ("FAILED", "FINDING_OPEN"): (
                    f"The mean payload rate over {window_s} s was below {limit} Mbps "
                    f"for the full {sustained_s} s."
                ),
                ("PASSED", "CONDITION_FALSE"): (
                    f"The mean payload rate over {window_s} s is at least {limit} Mbps."
                ),
                ("PENDING", "CONDITION_HOLDS"): (
                    f"The mean payload rate over {window_s} s is below {limit} Mbps."
                ),
                ("NOT_COMPLETED", "WINDOW_FILLING"): (
                    f"The rate needs {window_s} s of reports without a gap."
                ),
                ("NOT_COMPLETED", "NO_TRANSFER"): ("No bytes arrive. The stall check decides."),
                ("NOT_COMPLETED", "INTERVAL_WITHOUT_BYTES"): (
                    "Slow, but not every report brought bytes."
                ),
                ("UNAVAILABLE", "PATTERN_WITHOUT_RULE"): (
                    "Bytes come and go in a way that no rule can judge, for at least "
                    f"{p.download_stalled_after_ms // 1000} s."
                ),
                ("UNAVAILABLE", "NOT_CONNECTED"): "The vehicle reports no connection.",
                ("NOT_APPLICABLE", "PACKAGE_COMPLETE"): "All bytes have been received.",
                ("NOT_APPLICABLE", "OTHER_STAGE"): (
                    f"This check belongs to the download, not to {where}."
                ),
                ("NOT_APPLICABLE", "RUN_ENDED"): "The vehicle sent its final report.",
            }[(result, reason_code)]
        if code == "PROGRESS_REPORTING_MISMATCH":
            limit = p.progress_mismatch_gt_pp
            sustained_s = p.progress_mismatch_sustained_ms // 1000
            return {
                ("FAILED", "FINDING_OPEN"): (
                    f"The display has been more than {limit} points behind the "
                    f"received bytes for the full {sustained_s} s."
                ),
                ("PASSED", "CONDITION_FALSE"): (
                    f"The display is at most {limit} points behind the received bytes."
                ),
                ("PENDING", "CONDITION_HOLDS"): (
                    f"The display is more than {limit} points behind the received bytes."
                ),
                ("NOT_COMPLETED", "NO_TRANSFER"): (
                    "The display is behind, but no bytes arrive to compare with."
                ),
                ("UNAVAILABLE", "NOT_CONNECTED"): "The vehicle reports no connection.",
                ("NOT_APPLICABLE", "OTHER_STAGE"): (
                    f"This check belongs to the download, not to {where}."
                ),
                ("NOT_APPLICABLE", "RUN_ENDED"): "The vehicle sent its final report.",
            }[(result, reason_code)]
        if code == "FINAL_REPORT":
            return {
                ("PASSED", "REPORTED_COMPLETED"): "The final report says COMPLETED.",
                ("FAILED", "REPORTED_FAILED"): "The final report says FAILED.",
                ("UNAVAILABLE", "REPORTED_CANCELLED"): "The final report says CANCELLED.",
            }[(result, reason_code)]
        if code == "COVERAGE":
            return {
                "DISPLAY_AHEAD_WITHOUT_RULE": (
                    f"The display is more than {p.progress_mismatch_gt_pp} points ahead "
                    "of the received bytes. No rule watches this."
                ),
                "PACKAGE_COMPLETE_WITHOUT_RULE": (
                    "All bytes are there, but the stage has not changed. No rule watches this."
                ),
                "CONNECTION_LOST_WITHOUT_RULE": "No rule watches a lost connection.",
                "STAGE_WITHOUT_RULE": f"No rule watches the stage {stage}.",
            }[reason_code]
        raise KeyError((code, result, reason_code))

    def _check(
        self,
        code: str,
        result: str,
        reason_code: str,
        *,
        stage: str | None = None,
        occurrence_id: str | None = None,
        window_start: int | None = None,
        required: int | None = None,
    ) -> Check:
        return Check(
            code=code,
            result=result,
            reason_code=reason_code,
            reason=self._check_text(code, result, reason_code, stage=stage),
            window_start_sim_ms=window_start,
            required_ms=required,
            occurrence_id=occurrence_id,
        )

    def _download_checks(
        self,
        latest: ObservedSnapshot,
        *,
        full: bool,
        gap: Decimal,
        situation: str,
        run: Sequence[ObservedSnapshot],
        q: Sequence[ObservedSnapshot],
        now: int,
    ) -> list[Check]:
        checks: list[Check] = []
        stall = self._active("DOWNLOAD_STALLED")
        low = self._active("NETWORK_THROUGHPUT_LOW")
        mismatch = self._active("PROGRESS_REPORTING_MISMATCH")
        stall_open = stall is not None and stall.status is FindingStatus.OPEN
        low_open = low is not None and low.status is FindingStatus.OPEN
        mismatch_open = mismatch is not None and mismatch.status is FindingStatus.OPEN

        # DOWNLOAD_STALLED -- judged at reports, not between them.
        if stall_open:
            checks.append(
                self._check(
                    "DOWNLOAD_STALLED",
                    "FAILED",
                    "FINDING_OPEN",
                    occurrence_id=stall.occurrence_id,
                )
            )
        elif full:
            checks.append(self._check("DOWNLOAD_STALLED", "NOT_APPLICABLE", "PACKAGE_COMPLETE"))
        elif len(run) < 2:
            checks.append(
                self._check("DOWNLOAD_STALLED", "NOT_COMPLETED", "FIRST_REPORT_AFTER_GAP")
            )
        elif run[-1].retained_bytes < run[-2].retained_bytes:
            checks.append(self._check("DOWNLOAD_STALLED", "NOT_COMPLETED", "BYTES_FELL"))
        elif run[-1].retained_bytes > run[-2].retained_bytes:
            checks.append(self._check("DOWNLOAD_STALLED", "PASSED", "CONDITION_FALSE"))
        else:
            start = self._pending_start.get("DOWNLOAD_STALLED")
            if start is None:
                start = self._unchanged_since(run)
            checks.append(
                self._check(
                    "DOWNLOAD_STALLED",
                    "PENDING",
                    "CONDITION_HOLDS",
                    window_start=start,
                    required=self.policy.download_stalled_after_ms,
                )
            )

        # NETWORK_THROUGHPUT_LOW -- bytes decide, never the reported rate.
        if low_open:
            checks.append(
                self._check(
                    "NETWORK_THROUGHPUT_LOW",
                    "FAILED",
                    "FINDING_OPEN",
                    occurrence_id=low.occurrence_id,
                )
            )
        elif full:
            checks.append(
                self._check("NETWORK_THROUGHPUT_LOW", "NOT_APPLICABLE", "PACKAGE_COMPLETE")
            )
        else:
            window = self._throughput_window(run)
            if window is None:
                start = run[0].source_sim_ms if run else latest.source_sim_ms
                checks.append(
                    self._check(
                        "NETWORK_THROUGHPUT_LOW",
                        "NOT_COMPLETED",
                        "WINDOW_FILLING",
                        window_start=start,
                        required=self.policy.throughput_low_window_ms,
                    )
                )
            else:
                mean, _, all_positive, _ = window
                if mean >= self.policy.throughput_low_lt_mbps:
                    checks.append(
                        self._check("NETWORK_THROUGHPUT_LOW", "PASSED", "CONDITION_FALSE")
                    )
                elif mean > 0 and all_positive:
                    start = self._pending_start.get("NETWORK_THROUGHPUT_LOW")
                    if start is None:
                        start = max(
                            now,
                            self._evidence_reset_sim_ms.get("NETWORK_THROUGHPUT_LOW", 0),
                        )
                    checks.append(
                        self._check(
                            "NETWORK_THROUGHPUT_LOW",
                            "PENDING",
                            "CONDITION_HOLDS",
                            window_start=start,
                            required=self.policy.throughput_low_sustained_ms,
                        )
                    )
                else:
                    pattern_start = self._low_pattern_start_sim_ms
                    stall_blocks = stall is not None and stall.status is FindingStatus.OPEN
                    if (
                        pattern_start is not None
                        and now - pattern_start >= self.policy.download_stalled_after_ms
                        and not stall_blocks
                    ):
                        checks.append(
                            self._check(
                                "NETWORK_THROUGHPUT_LOW",
                                "UNAVAILABLE",
                                "PATTERN_WITHOUT_RULE",
                            )
                        )
                    elif mean <= 0:
                        checks.append(
                            self._check(
                                "NETWORK_THROUGHPUT_LOW",
                                "NOT_COMPLETED",
                                "NO_TRANSFER",
                            )
                        )
                    else:
                        checks.append(
                            self._check(
                                "NETWORK_THROUGHPUT_LOW",
                                "NOT_COMPLETED",
                                "INTERVAL_WITHOUT_BYTES",
                            )
                        )

        # PROGRESS_REPORTING_MISMATCH -- exact gap from bytes, never rounded.
        if mismatch_open:
            checks.append(
                self._check(
                    "PROGRESS_REPORTING_MISMATCH",
                    "FAILED",
                    "FINDING_OPEN",
                    occurrence_id=mismatch.occurrence_id,
                )
            )
        elif gap <= self.policy.progress_mismatch_gt_pp:
            checks.append(self._check("PROGRESS_REPORTING_MISMATCH", "PASSED", "CONDITION_FALSE"))
        elif len(q) < 2 or latest.retained_bytes <= q[-2].retained_bytes:
            checks.append(
                self._check("PROGRESS_REPORTING_MISMATCH", "NOT_COMPLETED", "NO_TRANSFER")
            )
        else:
            start = self._pending_start.get("PROGRESS_REPORTING_MISMATCH")
            if start is None:
                start = latest.delivered_sim_ms
            checks.append(
                self._check(
                    "PROGRESS_REPORTING_MISMATCH",
                    "PENDING",
                    "CONDITION_HOLDS",
                    window_start=start,
                    required=self.policy.progress_mismatch_sustained_ms,
                )
            )
        return checks

    def _build_checks(self, now: int) -> tuple[Assessment, tuple[Check, ...], tuple[str, ...]]:
        """Project the checks from the rule state of this evaluation second."""

        latest = self._latest
        suspended = tuple(
            sorted(
                finding.occurrence_id
                for finding in self._findings.values()
                if finding.status is FindingStatus.SUSPENDED
            )
        )
        checks: list[Check] = []
        terminal = latest is not None and latest.terminal_report
        if terminal:
            assert latest is not None
            stage = latest.reported_stage.value
            for code in RULES:
                finding = self._active(code)
                if finding is not None and finding.status is FindingStatus.OPEN:
                    checks.append(
                        self._check(
                            code,
                            "FAILED",
                            "FINDING_OPEN",
                            occurrence_id=finding.occurrence_id,
                        )
                    )
                else:
                    checks.append(self._check(code, "NOT_APPLICABLE", "RUN_ENDED"))
            verification = self._active("VERIFICATION_FAILED")
            if latest.reported_stage is OtaStage.COMPLETED:
                checks.append(self._check("FINAL_REPORT", "PASSED", "REPORTED_COMPLETED"))
            elif latest.reported_stage is OtaStage.FAILED:
                checks.append(
                    self._check(
                        "FINAL_REPORT",
                        "FAILED",
                        "REPORTED_FAILED",
                        occurrence_id=(
                            verification.occurrence_id
                            if verification is not None
                            and verification.status is FindingStatus.OPEN
                            else None
                        ),
                    )
                )
            else:
                checks.append(self._check("FINAL_REPORT", "UNAVAILABLE", "REPORTED_CANCELLED"))
            return aggregate(checks, bool(suspended)), tuple(checks), suspended

        stale = self._active("TELEMETRY_STALE")
        if stale is not None and stale.status is FindingStatus.OPEN:
            checks.append(
                self._check(
                    "TELEMETRY_STALE",
                    "FAILED",
                    "FINDING_OPEN",
                    occurrence_id=stale.occurrence_id,
                )
            )
            why = "NO_REPORT_YET" if latest is None else "REPORTS_STALE"
            for code in RULES[1:]:
                checks.append(self._check(code, "UNAVAILABLE", why))
            return aggregate(checks, bool(suspended)), tuple(checks), suspended

        if latest is None:
            for code in RULES:
                checks.append(self._check(code, "UNAVAILABLE", "NO_REPORT_YET"))
            return aggregate(checks, bool(suspended)), tuple(checks), suspended

        checks.append(self._check("TELEMETRY_STALE", "PASSED", "CONDITION_FALSE"))
        retries = self._active("EXCESSIVE_RETRIES")
        if retries is not None and retries.status is FindingStatus.OPEN:
            checks.append(
                self._check(
                    "EXCESSIVE_RETRIES",
                    "FAILED",
                    "FINDING_OPEN",
                    occurrence_id=retries.occurrence_id,
                )
            )
        elif self._retry_counter_rise(now) <= self.policy.excessive_retries_gt:
            checks.append(self._check("EXCESSIVE_RETRIES", "PASSED", "CONDITION_FALSE"))
        else:
            checks.append(
                self._check("EXCESSIVE_RETRIES", "NOT_COMPLETED", "RETRIES_PARTLY_UNSEEN")
            )

        stage = latest.reported_stage
        connected = latest.connected
        full = latest.retained_bytes >= latest.package_size_bytes
        gap = latest.retained_progress_pct - latest.displayed_progress_pct
        if stage is not OtaStage.DOWNLOADING:
            situation = "OTHER_STAGE"
        elif not connected:
            situation = "NOT_CONNECTED"
        elif full:
            situation = "PACKAGE_COMPLETE"
        elif gap < -self.policy.progress_mismatch_gt_pp:
            situation = "DISPLAY_AHEAD"
        else:
            situation = "DOWNLOADING"

        if situation in ("OTHER_STAGE", "NOT_CONNECTED"):
            for code in RULES[2:]:
                finding = self._active(code)
                if finding is not None and finding.status is FindingStatus.OPEN:
                    checks.append(
                        self._check(
                            code,
                            "FAILED",
                            "FINDING_OPEN",
                            occurrence_id=finding.occurrence_id,
                        )
                    )
                elif situation == "NOT_CONNECTED":
                    checks.append(self._check(code, "UNAVAILABLE", "NOT_CONNECTED"))
                else:
                    checks.append(
                        self._check(
                            code,
                            "NOT_APPLICABLE",
                            "OTHER_STAGE",
                            stage=stage.value,
                        )
                    )
        else:
            checks.extend(
                self._download_checks(
                    latest,
                    full=full,
                    gap=gap,
                    situation=situation,
                    run=self._download_run(connected_required=True),
                    q=self._download_run(connected_required=False),
                    now=now,
                )
            )
        if situation in SIXTH:
            _, result, reason_code = SIXTH[situation]
            checks.append(self._check("COVERAGE", result, reason_code, stage=stage.value))
        return aggregate(checks, bool(suspended)), tuple(checks), suspended

    def _result(self, now: int) -> DiagnosticResult:
        stale = self._active("TELEMETRY_STALE")
        latest = self._latest
        latest_heartbeat = self._latest_heartbeat
        age = now if latest_heartbeat is None else now - latest_heartbeat.source_sim_ms
        terminal = latest is not None and latest.terminal_report
        stale_by_age = (not terminal) and age >= self.policy.telemetry_stale_after_ms
        unavailable = stale is not None or stale_by_age or latest is None
        open_findings = [
            finding for finding in self._findings.values() if finding.status is FindingStatus.OPEN
        ]
        suspended = [
            finding
            for finding in self._findings.values()
            if finding.status is FindingStatus.SUSPENDED
        ]
        if terminal and latest.reported_stage is OtaStage.FAILED:
            summary = SummaryCode.CONFIRMED_FAILURE
            detail = "A fresh terminal report reports FAILED."
        elif unavailable:
            summary = SummaryCode.INSUFFICIENT_EVIDENCE
            detail = (
                "No usable fresh observation is available. Current conditions are unknown."
                if stale is not None or stale_by_age
                else "No observation has been received yet."
            )
        elif open_findings:
            summary = SummaryCode.ABNORMAL_OBSERVATION
            detail = "Supported abnormal observations: " + ", ".join(
                sorted(finding.code for finding in open_findings)
            )
        elif suspended:
            summary = SummaryCode.INSUFFICIENT_EVIDENCE
            detail = "Fresh follow-up has not yet confirmed or cleared suspended findings."
        elif terminal or self._fresh_sample_count() >= 2:
            summary = SummaryCode.NORMAL_OPERATION
            detail = "Fresh evidence is sufficient and no supported abnormal observation is active."
        else:
            summary = SummaryCode.INSUFFICIENT_EVIDENCE
            detail = "One fresh sample is not enough to establish normal operation."

        findings = tuple(
            sorted(
                self._findings.values(),
                key=lambda finding: (
                    finding.first_seen_sim_ms,
                    finding.detected_sim_ms,
                    finding.code,
                    finding.occurrence_id,
                ),
            )
        )
        if summary is SummaryCode.INSUFFICIENT_EVIDENCE:
            summary_evidence_grade = EvidenceGrade.INSUFFICIENT
        elif summary is SummaryCode.ABNORMAL_OBSERVATION:
            ranking = {
                EvidenceGrade.INSUFFICIENT: 0,
                EvidenceGrade.LIMITED: 1,
                EvidenceGrade.MODERATE: 2,
                EvidenceGrade.STRONG: 3,
            }
            summary_evidence_grade = max(
                (finding.evidence_grade for finding in open_findings),
                key=ranking.__getitem__,
            )
        else:
            summary_evidence_grade = EvidenceGrade.STRONG
        assessment, checks, suspended_ids = self._build_checks(now)
        return DiagnosticResult(
            evaluation_sim_ms=now,
            policy_version=self.policy.version,
            policy_hash=self.policy.policy_hash,
            summary=summary,
            summary_detail=detail,
            summary_evidence_grade=summary_evidence_grade,
            fresh_valid_samples=self._fresh_sample_count(),
            findings=findings,
            events=tuple(self._events),
            assessment=assessment,
            checks=checks,
            suspended=suspended_ids,
        )

    def _fresh_sample_count(self) -> int:
        if self._fresh_epoch_start_sim_ms is None:
            return 0
        return sum(
            1 for obs in self._accepted if obs.source_sim_ms >= self._fresh_epoch_start_sim_ms
        )


def evaluate(
    observations: Sequence[ObservedSnapshot],
    policy: DiagnosticPolicy,
    evaluation_sim_ms: int,
) -> DiagnosticResult:
    """Replay fixtures with only observed history, policy and evaluation time.

    This convenience entry point creates a fresh evaluator, advances every
    virtual second, and returns the result. It accepts no other inputs.
    """

    engine = DiagnosticEngine(policy)
    return engine.evaluate(observations, evaluation_sim_ms)


def normalize_result(result: DiagnosticResult) -> str:
    """Canonical text used to compare equivalent diagnostic outputs."""

    return result.model_dump_json()
