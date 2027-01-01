"""Which delivered reports a finding names: enough to work its rule out again.

Each function gets the accepted reports of one window and returns a ``Choice``. The rule
itself has decided already; nothing here changes a time, a value or a conclusion. At most
``limit`` reports are named. What the rule needs comes first, the others are spread over
the time between. A baseline that was not delivered is not replaced by another report.
"""

from __future__ import annotations

import itertools
from bisect import insort
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ota_sim.diagnostics.contracts import JsonScalar
from ota_sim.observation.contracts import ObservedSnapshot

Reports = Sequence[ObservedSnapshot]
SELECTION_KEYS = (
    "reports_in_window",
    "first_report_sim_ms",
    "last_report_sim_ms",
)


@dataclass(frozen=True, slots=True)
class Choice:
    """The named reports and, when some of the window are left out, what the window has."""

    refs: tuple[int, ...]
    selection: Mapping[str, JsonScalar] = field(default_factory=dict)


def choose(
    window: Reports, needed: Iterable[int], limit: int, others: Sequence[int] | None = None
) -> Choice:
    """Name the needed places of a window in their order, then others where the gap is widest."""

    picked: set[int] = set()
    for place in needed:
        if len(picked) < limit:
            picked.add(place)
    rest = range(len(window)) if others is None else sorted({*others, *picked})
    named = sorted(rest.index(place) for place in picked)
    while len(named) < min(limit, len(rest)):
        edges = itertools.pairwise([-1, *named, len(rest)])
        before, after = max(edges, key=lambda pair: pair[1] - pair[0])
        insort(named, (before + after) // 2)
    picked = {rest[position] for position in named}
    refs = tuple(window[place].source_sequence for place in sorted(picked))
    if len(refs) == len(window):
        return Choice(refs)
    values = (len(window), window[0].source_sim_ms, window[-1].source_sim_ms)
    return Choice(refs, dict(zip(SELECTION_KEYS, values, strict=True)))


def in_force(reports: Reports, sim_ms: int) -> int:
    """The place of the last report delivered at or before a moment; 0 when there is none."""

    place = len(reports) - 1
    while place > 0 and reports[place].delivered_sim_ms > sim_ms:
        place -= 1
    return max(place, 0)


def held_since(run: Reports, begin: int, limit: int) -> Choice:
    """A condition that each report since ``begin`` shows, and the report before it."""

    start = max(begin - 1, 0)
    window = run[start:]
    newest = len(window) - 1
    return choose(window, (newest, begin - start, 0), limit)


def rate_window_start(run: Reports, end: int, width_ms: int) -> int | None:
    """The newest report that is at least one complete window older than another one."""

    place = end
    while place >= 0 and run[end].source_sim_ms - run[place].source_sim_ms < width_ms:
        place -= 1
    return place if place >= 0 else None


def rate_held_since(run: Reports, begin: int, width_ms: int, limit: int) -> Choice:
    """A mean rate that held from ``begin`` until now, shown by complete windows.

    The windows follow each other from the newest report back to the one that ended at
    ``begin``, so that every moment lies in one of them. More such rows, shifted in time,
    follow as long as there is room: a single report without the one a window earlier
    would say nothing about a rate.
    """

    first = rate_window_start(run, begin, width_ms)
    if first is None:
        first = 0
    window = run[first:]
    begin -= first

    def row(end: int) -> list[int]:
        places = [end]
        while places[-1] > begin:
            earlier = rate_window_start(window, places[-1], width_ms)
            if earlier is None:
                break
            places.append(earlier)
        return places

    needed = [*row(len(window) - 1), begin, 0]
    picked = set(needed)
    newest = len(window) - 1
    inner = rate_window_start(window, newest, width_ms) or 0
    ends = list(range(inner + 1, newest))
    while ends and len(picked) < limit:
        # The next row ends where the newest window has the widest gap.
        named = [inner, *(p for p in sorted(picked) if inner < p < newest), newest]
        before, after = max(itertools.pairwise(named), key=lambda pair: pair[1] - pair[0])
        end = (before + after) // 2
        if end in picked or end not in ends:
            break
        ends.remove(end)
        more = [place for place in row(end) if place not in picked]
        if len(picked) + len(more) > limit:
            break
        needed += more
        picked.update(more)
    return choose(window, needed, limit)


def rate_begin(
    run: Reports, width_ms: int, needed_ms: int, now: int, fits: Callable[[int, int], bool]
) -> int:
    """Back from the newest report while its window fits, until the needed time is covered."""

    begin = len(run) - 1
    while begin > 0 and now - run[begin].delivered_sim_ms < needed_ms:
        start = rate_window_start(run, begin - 1, width_ms)
        if start is None or not fits(start, begin - 1):
            break
        begin -= 1
    return begin


def retries_counted(reports: Reports, risen: Sequence[int], allowed: int, limit: int) -> Choice:
    """The report before the first counted retry, and those in which the counter rose.

    ``risen`` holds the places of the counted reports in ``reports``, oldest first.
    """

    start = risen[0] - 1
    window = reports[start:]
    places = [place - start for place in risen]
    newest = len(window) - 1
    falls = any(b.retries < a.retries for a, b in itertools.pairwise(window))
    if not falls:
        # The counter only rises, so its difference between two reports counts all retries.
        needed = [places[-1], 0, places[0]]
    else:
        # A difference across a fall would hide retries: show single steps, newest first.
        needed = []
        seen = 0
        for place in reversed(places):
            needed += [place, place - 1]
            seen += window[place].retries - window[place - 1].retries
            if seen > allowed:
                break
    return choose(window, [*needed, 0, newest], limit, others=places)


def quiet_since(reports: Reports, begin: int, moved: int | None, limit: int) -> Choice:
    """No retry since ``begin``, and two reports that show new bytes, ending at ``moved``."""

    start = begin if moved is None else min(begin, moved - 1)
    window = reports[start:]
    needed = [len(window) - 1, begin - start]
    if moved is not None:
        needed += [moved - start, moved - 1 - start]
    return choose(window, needed, limit)
