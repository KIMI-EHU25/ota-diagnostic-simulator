"""Work each rule out again from the reports that a finding names, and from nothing else.

This is a reader with a pencil: it knows the rules from ``docs/diagnostic-policy.md`` and
the numbers of the policy, it does not import the engine, and it gets only the named
reports and the moment of the entry.  ``follows`` answers whether the entry follows from
them.  ``in_place`` looks at all delivered reports as well and answers whether the named
ones are the right kind: nothing from before a recovery or from behind a break, nothing
later, the baseline when there is one, and an honest word about what was left out.
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from ota_sim.observation.contracts import ObservedSnapshot

NOTE = ("reports_in_window", "first_report_sim_ms", "last_report_sim_ms")
OPENING = ("FINDING_OPENED", "FINDING_RESUMED")
Reports = Sequence[ObservedSnapshot]


def _gap_pp(report: ObservedSnapshot) -> Decimal:
    received = Decimal(report.retained_bytes) * 100 / report.package_size_bytes
    return received - report.displayed_progress_pct


def _downloading(report: ObservedSnapshot) -> bool:
    return report.reported_stage.value == "DOWNLOADING"


def _tail(reports: Reports, fits: Any) -> list[ObservedSnapshot]:
    """The newest named reports that all have a property."""

    return list(itertools.takewhile(fits, reversed(reports)))[::-1]


def _mean_windows(reports: Reports, policy: Any) -> list[tuple[int, int, int, Decimal]]:
    """Complete windows between two named reports: start, end, delivery of the end, mean."""

    width, beat = policy.throughput_low_window_ms, policy.expected_heartbeat_ms
    found = []
    for place, end in enumerate(reports):
        starts = [r for r in reports[:place] if end.source_sim_ms - r.source_sim_ms >= width]
        if not starts or end.source_sim_ms - starts[-1].source_sim_ms >= width + beat:
            continue
        span = end.source_sim_ms - starts[-1].source_sim_ms
        bits = (end.retained_bytes - starts[-1].retained_bytes) * 8
        mean = Decimal(bits) / span / 1000
        found.append((starts[-1].source_sim_ms, end.source_sim_ms, end.delivered_sim_ms, mean))
    return found


def _rate_held(reports: Reports, now: int, policy: Any, fits: Any) -> int | None:
    """For how long a mean has fitted until now: windows that touch, back from the newest."""

    windows = _mean_windows(reports, policy)
    if not windows or windows[-1][1] != reports[-1].source_sim_ms or not fits(windows[-1][3]):
        return None
    reach, since = windows[-1][0], windows[-1][2]
    for start, end, delivered, mean in reversed(windows[:-1]):
        if end < reach or not fits(mean):
            break
        reach, since = min(reach, start), delivered
    return now - since


def _rises(reports: Reports, now: int, policy: Any) -> int:
    begin = now - policy.excessive_retries_window_ms
    return sum(
        max(0, later.retries - earlier.retries)
        for earlier, later in itertools.pairwise(reports)
        if begin < later.delivered_sim_ms <= now
    )


def follows(
    code: str, phase: str, reason: str | None, reports: Reports, now: int, policy: Any
) -> tuple[bool, str]:
    """Does this entry follow from these reports?  The second part says what was seen."""

    if code == "TELEMETRY_STALE" and not reports:
        return phase == "FINDING_OPENED" and now >= policy.telemetry_stale_after_ms, "no report"
    if not reports:
        return False, "no report is named"
    last = reports[-1]
    if last.delivered_sim_ms > now:
        return False, "a report from after the entry"
    if reason in ("TRANSFER_COMPLETED", "CONFIRMED_TRANSFER_COMPLETION"):
        return last.retained_bytes >= last.package_size_bytes, "all bytes are there"
    if phase == "FINDING_ENDED_UNRESOLVED" or reason == "VALID_TERMINAL_REPORT":
        return last.terminal_report, "a final report"
    if reason == "SYNCHRONIZED_TERMINAL_REPORT":
        near = abs(_gap_pp(last)) <= policy.progress_mismatch_clear_lte_pp
        return last.terminal_report and near, "a final report with the right display"
    if code == "VERIFICATION_FAILED":
        failed = last.failure_code is not None and last.failure_code.value == code
        return last.terminal_report and failed, "the final report"
    if phase == "FINDING_SUSPENDED":
        if reason == "NETWORK_DISCONNECTED":
            return not last.connected, "a report without connection"
        if reason is not None and reason.startswith("STAGE_"):
            return last.reported_stage.value == reason.removeprefix("STAGE_"), "another stage"
        return True, "no reports: there is nothing to work out"

    if code == "TELEMETRY_STALE":
        if phase == "FINDING_RECOVERED":
            beats = [r for r in reports if r.heartbeat][-policy.telemetry_recovery_samples :]
            steps = [b.source_sim_ms - a.source_sim_ms for a, b in itertools.pairwise(beats)]
            enough = len(beats) == policy.telemetry_recovery_samples
            fresh = now - beats[-1].source_sim_ms < policy.telemetry_stale_after_ms
            return enough and fresh and set(steps) == {policy.expected_heartbeat_ms}, str(steps)
        age = now - last.source_sim_ms
        return not last.heartbeat or age >= policy.telemetry_stale_after_ms, f"age {age} ms"

    if code == "EXCESSIVE_RETRIES" and phase != "FINDING_RECOVERED":
        seen = _rises(reports, now, policy)
        return seen > policy.excessive_retries_gt, f"{seen} retries"
    if code == "EXCESSIVE_RETRIES":
        # A counter that falls is no retry; one that rises is.
        begin = len(reports) - 1
        while begin > 0 and reports[begin - 1].retries >= reports[begin].retries:
            begin -= 1
        quiet = reports[begin:]
        held = now - quiet[0].delivered_sim_ms
        moved = any(b.retained_bytes > a.retained_bytes for a, b in itertools.pairwise(quiet))
        return held >= policy.excessive_retries_clear_quiet_ms and moved, f"{held} ms quiet"

    if code == "PROGRESS_REPORTING_MISMATCH" and phase == "FINDING_RECOVERED":
        near = _tail(reports, lambda r: abs(_gap_pp(r)) <= policy.progress_mismatch_clear_lte_pp)
        held = now - near[0].delivered_sim_ms if near else -1
        return held >= policy.progress_mismatch_clear_sustained_ms, f"{held} ms together"

    if not (_downloading(last) and now - last.source_sim_ms < 2 * policy.expected_heartbeat_ms):
        return False, "the newest named report is no present report of a download"
    if code == "DOWNLOAD_STALLED":
        if phase == "FINDING_RECOVERED":
            a, b, c = (*([None] * 3), *reports)[-3:]
            return (
                a is not None and a.retained_bytes < b.retained_bytes < c.retained_bytes
            ), "two increases"
        same = _tail(
            reports,
            lambda r: r.retained_bytes == last.retained_bytes and r.connected and _downloading(r),
        )
        held = now - same[0].delivered_sim_ms
        return held >= policy.download_stalled_after_ms, f"{held} ms without new bytes"
    if code == "NETWORK_THROUGHPUT_LOW":
        if phase == "FINDING_RECOVERED":
            need = policy.throughput_recovery_sustained_ms
            held = _rate_held(
                reports, now, policy, lambda mean: mean >= policy.throughput_recovery_gte_mbps
            )
        else:
            need = policy.throughput_low_sustained_ms
            held = _rate_held(
                reports, now, policy, lambda mean: 0 < mean < policy.throughput_low_lt_mbps
            )
        return held is not None and held >= need, f"{held} ms at this rate"
    if code == "PROGRESS_REPORTING_MISMATCH":
        behind = _tail(reports, lambda r: _gap_pp(r) > policy.progress_mismatch_gt_pp)
        held = now - behind[0].delivered_sim_ms if behind else -1
        growing = len(reports) >= 2 and all(
            b.retained_bytes > a.retained_bytes for a, b in itertools.pairwise(reports)
        )
        return growing and held >= policy.progress_mismatch_sustained_ms, f"{held} ms behind"
    raise KeyError(code)


def accepted(delivered: Reports, now: int) -> list[ObservedSnapshot]:
    """The delivered reports that count: each number once, never an older one after a newer."""

    kept: list[ObservedSnapshot] = []
    order = sorted(delivered, key=lambda r: (r.delivered_sim_ms, r.source_sequence))
    for report in order:
        if report.delivered_sim_ms > now:
            break
        if kept and (
            report.source_sequence <= kept[-1].source_sequence
            or report.source_sim_ms < kept[-1].source_sim_ms
        ):
            continue
        kept.append(report)
    return kept


def in_place(
    code: str,
    phase: str,
    reason: str | None,
    refs: Sequence[int],
    values: Mapping[str, Any],
    delivered: Reports,
    now: int,
    policy: Any,
    recovered_at: int | None,
    silence: tuple[int, int] | None = None,
) -> list[str]:
    """What is wrong with the kind of reports that are named; nothing is an empty list.

    ``recovered_at`` is the last recovery of the same rule.  ``silence`` is the end of the
    last silence: the first fresh report after it, and the moment when it was over.
    """

    wrong: list[str] = []
    counted = accepted(delivered, now)
    place = {r.source_sequence: i for i, r in enumerate(counted)}
    if len(refs) > policy.evidence_sample_limit:
        wrong.append("more reports than allowed")
    if list(refs) != sorted(set(refs)):
        wrong.append("not in order, or twice")
    if not set(refs) <= set(place):
        return [*wrong, "a report that was not delivered by then, or that does not count"]
    if not refs:
        return wrong
    first, last = place[refs[0]], place[refs[-1]]
    window = counted[first : last + 1]

    # What was left out is said, and said rightly.
    noted = {name: values.get(name) for name in NOTE}
    if len(window) > len(refs):
        expected = (len(window), window[0].source_sim_ms, window[-1].source_sim_ms)
        if tuple(noted.values()) != expected:
            wrong.append(f"the entry says {noted}, the window is {expected}")
    elif noted["reports_in_window"] is not None:
        wrong.append("it speaks of a selection, but every report is named")
    if phase == "FINDING_SUSPENDED" and reason == "TELEMETRY_STALE":
        return wrong  # the reports of the last support, before the silence

    # Reports of the same second are judged one after the other, so the entry may be from
    # the first of them.
    if any(r.delivered_sim_ms <= now - 1000 for r in counted[last + 1 :]):
        wrong.append("the newest report is missing")
    counted = counted[: last + 1]
    if recovered_at is not None:
        # The report that was in force at the recovery is the first that may be named.
        in_force = max(i for i, r in enumerate(counted) if r.delivered_sim_ms <= recovered_at)
        if first < in_force:
            wrong.append("a report from before the last recovery")
    of_the_download = code in (
        "DOWNLOAD_STALLED",
        "NETWORK_THROUGHPUT_LOW",
        "PROGRESS_REPORTING_MISMATCH",
    )
    if of_the_download and phase in OPENING:
        unbroken = _unbroken(counted, code != "PROGRESS_REPORTING_MISMATCH", policy)
        if silence is not None:
            fresh = [i for i, r in enumerate(counted) if r.source_sim_ms >= silence[0]]
            unbroken = max(unbroken, fresh[0])
        if first < unbroken:
            wrong.append("a report from behind a break")
        over = None if silence is None else silence[1]
        wrong += _baseline(code, counted, place, refs, unbroken, policy, recovered_at, over)
    return wrong


def _unbroken(counted: Reports, connected: bool, policy: Any) -> int:
    """Where the newest unbroken part of the download begins.

    A heartbeat that did not come breaks it, also when other reports came meanwhile.
    """

    begin = len(counted)
    beat: ObservedSnapshot | None = None
    for i in range(len(counted) - 1, -1, -1):
        report = counted[i]
        if not _downloading(report) or (connected and not report.connected):
            break
        if (
            begin < len(counted)
            and counted[begin].source_sim_ms - report.source_sim_ms > policy.expected_heartbeat_ms
        ):
            break
        if report.heartbeat:
            if (
                beat is not None
                and beat.source_sim_ms - report.source_sim_ms > policy.expected_heartbeat_ms
            ):
                break
            beat = report
        begin = i
    return begin


def _baseline(
    code: str,
    counted: Reports,
    place: Mapping[int, int],
    refs: Sequence[int],
    unbroken: int,
    policy: Any,
    recovered_at: int | None,
    silence_over: int | None,
) -> list[str]:
    """The first report of the condition, and the one before it where there is one."""

    if code == "NETWORK_THROUGHPUT_LOW":
        return []
    last = counted[-1]
    if code == "DOWNLOAD_STALLED":

        def holds(i: int) -> bool:
            return counted[i].retained_bytes == last.retained_bytes
    else:

        def holds(i: int) -> bool:
            # During a silence this rule is not asked, so nothing began then; and the first
            # heartbeat after a missing one begins anew.
            asked = silence_over is None or counted[i].delivered_sim_ms > silence_over - 1000
            asked = asked and i >= after_gap
            grew = i > unbroken and counted[i].retained_bytes > counted[i - 1].retained_bytes
            return asked and grew and _gap_pp(counted[i]) > policy.progress_mismatch_gt_pp

    beats = [i for i, r in enumerate(counted) if r.heartbeat]
    after_gap = max(
        (
            b
            for a, b in itertools.pairwise(beats)
            if counted[b].source_sim_ms - counted[a].source_sim_ms > policy.expected_heartbeat_ms
        ),
        default=0,
    )
    earliest = unbroken
    if recovered_at is not None:
        in_force = max(i for i, r in enumerate(counted) if r.delivered_sim_ms <= recovered_at)
        earliest = max(earliest, in_force)
    begin = len(counted) - 1
    while begin - 1 >= earliest and holds(begin - 1):
        begin -= 1
    named = {place[n] for n in refs}
    wrong = []
    if begin not in named:
        wrong.append("the first report of the condition is missing")
    if begin - 1 >= earliest and begin - 1 not in named:
        wrong.append("the baseline is missing")
    if min(named) < begin - 1:
        wrong.append("a report from before the baseline")
    return wrong


def problems(result: Any, delivered: Reports, policy: Any) -> list[str]:
    """Every entry of every finding of a result, worked out again."""

    by_number = {r.source_sequence: r for r in accepted(delivered, result.evaluation_sim_ms)}
    found: list[str] = []
    recovered: dict[str, int] = {}
    silences = [
        (values["last_report_sim_ms"] - values["spacing_ms"] * (values["fresh_reports"] - 1), at)
        for f in result.findings
        for at, values in ((e.sim_ms, e.compared_values) for e in f.evidence_history)
        if "fresh_reports" in values
    ]
    for finding in sorted(result.findings, key=lambda f: f.detected_sim_ms):
        for entry in finding.evidence_history:
            phase = entry.phase.value
            where = f"{finding.code} {phase} {entry.reason} at {entry.sim_ms}"
            named = [by_number[n] for n in entry.sample_refs if n in by_number]
            ok, seen = follows(finding.code, phase, entry.reason, named, entry.sim_ms, policy)
            if not ok:
                found.append(f"{where}: does not follow from the named reports ({seen})")
            found += [
                f"{where}: {text}"
                for text in in_place(
                    finding.code,
                    phase,
                    entry.reason,
                    entry.sample_refs,
                    entry.compared_values,
                    delivered,
                    entry.sim_ms,
                    policy,
                    recovered.get(finding.code),
                    max((s for s in silences if s[1] <= entry.sim_ms), default=None),
                )
            ]
            if phase == "FINDING_RECOVERED" and finding.code != "TELEMETRY_STALE":
                recovered[finding.code] = entry.sim_ms
    return found


def present_problems(finding: Any, delivered: Reports, now: int, policy: Any) -> list[str]:
    """The reports that an open finding names now, when its rule still holds now.

    They show the condition at this moment, and for the full time of the rule as soon as
    it has lasted that long without a break; how it opened stands in its history.
    """

    counted = accepted(delivered, now)
    by_number = {r.source_sequence: r for r in counted}
    if not set(finding.sample_refs) <= set(by_number):
        return ["a report that was not delivered by then, or that does not count"]
    named = [by_number[n] for n in finding.sample_refs]
    values, code = finding.compared_values, finding.code
    if code == "TELEMETRY_STALE":
        # It stays open until a second fresh report, so the newest one may be young.
        newest = [counted[-1]] if counted else []
        return [] if named == newest else ["not the newest report"]
    if code == "EXCESSIVE_RETRIES":
        ok, seen = follows(code, "FINDING_OPENED", None, named, now, policy)
        return [] if ok else [f"does not hold now ({seen})"]
    run = counted[_unbroken(counted, code != "PROGRESS_REPORTING_MISMATCH", policy) :]
    if code == "DOWNLOAD_STALLED":
        same = _tail(named, lambda r: r.retained_bytes == named[-1].retained_bytes)
        held = now - same[0].delivered_sim_ms
        return [] if held == values["unchanged_elapsed_ms"] else [f"{held} ms, {dict(values)}"]
    if code == "NETWORK_THROUGHPUT_LOW":

        def low(mean: Decimal) -> bool:
            return 0 < mean < policy.throughput_low_lt_mbps

        grown = len(run) - 1
        while grown > 0 and run[grown].retained_bytes > run[grown - 1].retained_bytes:
            grown -= 1
        held, whole = (_rate_held(r, now, policy, low) for r in (named, run[grown:]))
        need = policy.throughput_low_sustained_ms
    else:
        behind = len(run) - 1
        while (
            behind > 1
            and run[behind - 1].retained_bytes > run[behind - 2].retained_bytes
            and _gap_pp(run[behind - 1]) > policy.progress_mismatch_gt_pp
        ):
            behind -= 1
        whole = now - run[behind].delivered_sim_ms
        tail = _tail(named, lambda r: _gap_pp(r) > policy.progress_mismatch_gt_pp)
        held = now - tail[0].delivered_sim_ms if tail else None
        need = policy.progress_mismatch_sustained_ms
    if held is None or held < min(need, 0 if whole is None else whole):
        return [f"shows {held} ms, {whole} ms were there and {need} ms are needed"]
    return []
