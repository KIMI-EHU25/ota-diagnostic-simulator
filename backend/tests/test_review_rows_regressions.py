"""Full-history expectations for 33 diagnostic scenarios under DIA-13.

Each parametrized case id names one scenario, e.g. ``test_review_row_holds[C01]``.  Every
case asserts its complete expected value: the full (time, lifecycle) event list for the
finding under test, the opening evidence sample references, or the complete
fresh-valid-sample count.  No case checks a prefix or a single event alone.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

import pytest

from ota_sim.diagnostics.contracts import DiagnosticResult
from ota_sim.diagnostics.engine import evaluate
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import ObservedSnapshot, OtaStage
from tests.helpers import snap

P = load_policy_v1()
B = 500_000_000

MM = "PROGRESS_REPORTING_MISMATCH"
RT = "EXCESSIVE_RETRIES"
ST = "DOWNLOAD_STALLED"
LO = "NETWORK_THROUGHPUT_LOW"

OPENED, RECOVERED, RESUMED, ENDED_UNRESOLVED, SUSPENDED = (
    "OPENED",
    "RECOVERED",
    "RESUMED",
    "ENDED_UNRESOLVED",
    "SUSPENDED",
)


def _events(r):
    return [
        (e.sim_ms // 1000, e.code, e.event_type.value.replace("FINDING_", "")) for e in r.events
    ]


def _rep(
    t, d=None, gap=0, ret=None, re=0, hb=None, stage=OtaStage.DOWNLOADING, conn=True, thr="1.6"
):
    r = B + t * 200_000 if ret is None else ret
    return dict(
        t=t,
        d=t if d is None else d,
        gap=gap,
        r=r,
        re=re,
        hb=(t % 5 == 0) if hb is None else hb,
        stage=stage,
        conn=conn,
        thr=thr,
    )


def _build(rows, package=10**9):
    rows = sorted(rows, key=lambda x: x["t"])
    return [
        snap(
            i + 1,
            int(x["t"] * 1000),
            stage=x["stage"],
            retained=x["r"],
            package=package,
            displayed=max(Decimal(0), Decimal(x["r"]) * 100 / package - x["gap"]),
            throughput=x["thr"],
            connected=x["conn"],
            retries=x["re"],
            delivered_sim_ms=int(x["d"] * 1000),
            heartbeat=x["hb"],
        )
        for i, x in enumerate(rows)
    ]


def _ck(code):
    def pick(r):
        return [(t, w) for t, c, w in _events(r) if c == code]

    return pick


def _r6(t, times=(10, 20, 30, 40, 50, 60)):
    return sum(1 for x in times if x <= t)


def _flat(a, b, **k):
    return [_rep(t, ret=0, thr="0", **k) for t in range(a, b + 1, 5)]


def _series(parts, special=None):
    tot = 0
    out = []
    for t in range(0, parts[-1][0] + 1, 5):
        inc = next(i for e, i in parts if t <= e)
        tot += inc if t else 0
        k = dict(ret=tot)
        k.update((special or {}).get(t, {}))
        out.append(_rep(t, **k))
    return out


def _retry_evidence(r):
    return [(e.sim_ms // 1000, e.evidence.sample_refs) for e in r.events if e.code == RT]


def _fresh_valid_samples(r):
    return r.fresh_valid_samples


@dataclass(frozen=True)
class _ReviewRow:
    row_id: str
    description: str
    observations: list[ObservedSnapshot]
    end_ms: int
    expected: object
    pick: Callable[[DiagnosticResult], object]


def _row(row_id, description, rows, end, expected, pick, package=10**9):
    return _ReviewRow(
        row_id=row_id,
        description=description,
        observations=_build(rows, package),
        end_ms=end * 1000,
        expected=expected,
        pick=pick,
    )


_s = list(range(0, 61, 5))
_t2 = [_rep(t, re=_r6(t, (5, 15, 25, 35, 45))) for t in range(0, 46, 5)] + [
    _rep(58, d=60, re=6),
    _rep(60, re=6, stage=OtaStage.FAILED, hb=False),
]

ROWS = [
    _row(
        "A04",
        "jump 0->6 in one fresh report at 30 s",
        [_rep(t, re=6 if t >= 30 else 0) for t in range(0, 36, 5)],
        30,
        [(30, OPENED)],
        _ck(RT),
    ),
    _row(
        "B02",
        "synced 55,60,65 then transition at 71 (heartbeat 70 lost, 6 s source gap)",
        [_rep(t, gap=0 if t in (0, 55, 60, 65) else 30) for t in range(0, 66, 5)] + [_rep(71)],
        74,
        [(35, OPENED)],
        _ck(MM),
    ),
    _row(
        "B04",
        "pending mismatch, heartbeat 20 lost but transitions at 18 and 22",
        [_rep(t, gap=0 if t == 0 else 30) for t in range(0, 61, 5) if t != 20]
        + [_rep(18, gap=30), _rep(22, gap=30)],
        60,
        [(55, OPENED)],
        _ck(MM),
    ),
    _row(
        "B07",
        "synced from 55; transitions 69 and 72, heartbeat 70 lost",
        [_rep(t, gap=0 if t in (0, 55, 60, 65) else 30) for t in range(0, 66, 5)]
        + [_rep(69), _rep(72)],
        73,
        [(35, OPENED), (72, RECOVERED)],
        _ck(MM),
    ),
    _row(
        "B10",
        "heartbeats 10 and 16 with a transition at 13 (6 s heartbeat spacing)",
        [
            _rep(t, gap=0 if t == 0 else 30, hb=t != 13)
            for t in (0, 5, 10, 13, 16, 21, 26, 31, 36, 41, 46)
        ],
        46,
        [(46, OPENED)],
        _ck(MM),
    ),
    _row(
        "C01",
        "both recovery heartbeats (200,205) delivered at 205, retry finding suspended",
        [_rep(t, re=_r6(t)) for t in range(0, 61, 5)]
        + [_rep(200, d=205, re=6)]
        + [_rep(t, re=6) for t in range(205, 811, 5)],
        810,
        [(60, OPENED), (75, SUSPENDED), (805, RECOVERED)],
        _ck(RT),
    ),
    _row(
        "C06",
        "mismatch only pending (5..20) before a stale period; fresh from 45",
        [_rep(t, gap=0 if t == 0 else 30) for t in [*range(0, 21, 5), *range(45, 86, 5)]],
        85,
        [(80, OPENED)],
        _ck(MM),
    ),
    _row(
        "T01",
        "one fresh heartbeat (80) after stale, then transition with 6th retry "
        "and FAILED in one tick (83)",
        [_rep(t, re=_r6(t)) for t in range(0, 51, 5)]
        + [_rep(80, re=5), _rep(82, d=83, re=6), _rep(83, re=6, stage=OtaStage.FAILED)],
        83,
        [],
        _ck(RT),
    ),
    _row(
        "T02",
        "last heartbeat 45; transition 58 (6th retry) and FAILED both delivered at 60 (age 15 s)",
        _t2,
        60,
        [],
        _ck(RT),
    ),
    _row("T03", "same as T02", _t2, 60, [], _ck(RT)),
    _row(
        "T06",
        "pending mismatch since 5; heartbeat 35 delivered at 36 with FAILED",
        [_rep(t, gap=0 if t == 0 else 30) for t in range(0, 31, 5)]
        + [_rep(35, d=36, gap=30), _rep(36, gap=30, stage=OtaStage.FAILED)],
        36,
        [],
        _ck(MM),
    ),
    _row(
        "T07",
        "open stall; heartbeat 125 delivered at 126 with FAILED",
        [
            *_flat(0, 120),
            _rep(125, d=126, ret=0, thr="0"),
            _rep(126, ret=0, thr="0", stage=OtaStage.FAILED),
        ],
        126,
        [(120, OPENED), (126, ENDED_UNRESOLVED)],
        _ck(ST),
    ),
    _row(
        "T08",
        "open stall; rise at 130, second rise at 135 delivered at 137 with FAILED",
        [
            *_flat(0, 125),
            _rep(130, ret=10**8),
            _rep(135, d=137, ret=2 * 10**8),
            _rep(137, ret=2 * 10**8, stage=OtaStage.FAILED),
        ],
        137,
        [(120, OPENED), (137, RECOVERED)],
        _ck(ST),
    ),
    _row(
        "T10",
        "open stall; 130 rise,135 rise,137 flat and FAILED 138 all at 138",
        [
            *_flat(0, 125),
            _rep(130, d=138, ret=10**8),
            _rep(135, d=138, ret=2 * 10**8),
            _rep(137, d=138, ret=2 * 10**8),
            _rep(138, ret=2 * 10**8, stage=OtaStage.FAILED),
        ],
        138,
        [(120, OPENED), (138, RECOVERED)],
        _ck(ST),
    ),
    _row(
        "P02",
        "pending mismatch; two qualifying heartbeats (20,25) delivered at 25",
        [_rep(t, d=25 if t == 20 else t, gap=0 if t == 0 else 30) for t in range(0, 56, 5)],
        55,
        [(35, OPENED)],
        _ck(MM),
    ),
    _row(
        "P06",
        "heartbeats 60 (no retry) and 65 (6th retry) delivered at 65: opening evidence "
        "names the carrier (seq 14), the five before it and the baseline (seq 1)",
        [
            _rep(t, d=65 if t == 60 else t, re=_r6(t, (5, 15, 25, 35, 45, 65)))
            for t in range(0, 66, 5)
        ],
        65,
        [(65, (1, 2, 4, 6, 8, 10, 14))],
        _retry_evidence,
    ),
    _row(
        "P09",
        "terminal tick with one earlier report: fresh_valid_samples counts every accepted "
        "report (8)",
        [_rep(t) for t in range(0, 26, 5)] + [_rep(30, d=31), _rep(31, stage=OtaStage.FAILED)],
        31,
        8,
        _fresh_valid_samples,
    ),
    _row(
        "P19",
        "open mismatch; synced 60,65,75; heartbeats 65 and 75 delivered at 75, heartbeat 70 lost",
        [
            _rep(t, d=75 if t == 65 else t, gap=0 if t in (0, 60, 65, 75, 80) else 30)
            for t in range(0, 81, 5)
            if t != 70
        ],
        80,
        [(35, OPENED)],
        _ck(MM),
    ),
    _row(
        "Q02",
        "heartbeat 300 lost, 305 delivered at 308; six retries by 60",
        [_rep(t, d=308 if t == 305 else t, re=_r6(t)) for t in range(0, 911, 5) if t != 300],
        910,
        [(60, OPENED), (908, RECOVERED)],
        _ck(RT),
    ),
    _row(
        "Q10",
        "bytes rise only from the last retry carrier (60) to 65, then flat",
        [_rep(t, ret=B + (1 if t >= 65 else 0), re=_r6(t)) for t in range(0, 661, 5)],
        660,
        [(60, OPENED), (660, RECOVERED)],
        _ck(RT),
    ),
    _row(
        "G01",
        "suspended stall, flat 130..245, heartbeat 245 delivered with rising 250",
        [
            *_flat(0, 120),
            _rep(125, ret=0, conn=False),
            *_flat(130, 240),
            _rep(245, d=250, ret=0),
            _rep(250, ret=10**7),
        ],
        250,
        [(120, OPENED), (125, SUSPENDED)],
        _ck(ST),
    ),
    _row(
        "G03",
        "open LOW, 3.2 Mbps from 95 (mean >=3 from 120), heartbeat 145 delivered with flat 150",
        _series([(90, 10**6), (145, 2 * 10**6), (150, 0)], {145: dict(d=150)}),
        150,
        [(90, OPENED)],
        _ck(LO),
        package=10**10,
    ),
    _row(
        "G04",
        "suspended LOW (disconnect at 95), slow again, heartbeat 185 delivered with fast 190",
        _series([(185, 10**6), (190, 20 * 10**6)], {95: dict(conn=False), 185: dict(d=190)}),
        190,
        [(90, OPENED), (95, SUSPENDED)],
        _ck(LO),
        package=10**10,
    ),
    _row(
        "G06",
        "suspended LOW, 3.2 Mbps from 100, heartbeat 155 delivered with flat 160",
        _series(
            [(95, 10**6), (155, 2 * 10**6), (160, 0)], {95: dict(conn=False), 155: dict(d=160)}
        ),
        160,
        [(90, OPENED), (95, SUSPENDED)],
        _ck(LO),
        package=10**10,
    ),
    _row(
        "G08",
        "suspended mismatch, synced 100..115, heartbeat 115 delivered with unsynced 120",
        [
            _rep(t, d=120 if t == 115 else t, gap=0 if t in (0, 100, 105, 110, 115) else 30)
            for t in [*_s, *range(100, 121, 5)]
        ],
        120,
        [(35, OPENED), (75, SUSPENDED)],
        _ck(MM),
    ),
    _row(
        "G09",
        "suspended mismatch, unsynced 100..130, heartbeat 130 delivered with synced 135",
        [
            _rep(t, d=135 if t == 130 else t, gap=0 if t in (0, 135) else 30)
            for t in [*_s, *range(100, 136, 5)]
        ],
        135,
        [(35, OPENED), (75, SUSPENDED)],
        _ck(MM),
    ),
    _row(
        "G12",
        "suspended retry finding, fresh from 200, heartbeat 795 delivered with a new retry at 800",
        [
            _rep(t, d=800 if t == 795 else t, re=_r6(t) + (t >= 800))
            for t in [*_s, *range(200, 801, 5)]
        ],
        800,
        [(60, OPENED), (75, SUSPENDED)],
        _ck(RT),
    ),
    _row(
        "S02",
        "suspended mismatch, gap 5 points at 120 (neither clearable nor qualifying)",
        [_rep(t, gap=0 if t == 0 else 5 if t == 120 else 30) for t in [*_s, *range(100, 161, 5)]],
        160,
        [(35, OPENED), (75, SUSPENDED), (155, RESUMED)],
        _ck(MM),
    ),
    _row(
        "S03",
        "suspended mismatch, synced 110,115, unsynced 120, synced from 125",
        [
            _rep(t, gap=0 if t in (0, 110, 115) or t >= 125 else 30)
            for t in [*_s, *range(100, 146, 5)]
        ],
        145,
        [(35, OPENED), (75, SUSPENDED), (140, RECOVERED)],
        _ck(MM),
    ),
    _row(
        "H04",
        "constant 2 s delivery latency; first qualifying report is a transition (8 -> 10)",
        [_rep(t, d=t + 2, gap=0 if t <= 5 else 30) for t in [*range(0, 41, 5), 8]],
        43,
        [(40, OPENED)],
        _ck(MM),
    ),
    _row("H02", "heartbeat 120 lost, flat from 0", _flat(0, 115), 120, [], _ck(ST)),
    _row(
        "R03",
        "suspended LOW, 3.2 Mbps from 100 to 165 (mean >=3 from 130)",
        _series([(95, 10**6), (165, 2 * 10**6)], {95: dict(conn=False)}),
        165,
        [(90, OPENED), (95, SUSPENDED), (160, RECOVERED)],
        _ck(LO),
        package=10**10,
    ),
    _row(
        "R04",
        "suspended mismatch, synced from 110",
        [_rep(t, gap=0 if t == 0 or t >= 110 else 30) for t in [*_s, *range(100, 131, 5)]],
        130,
        [(35, OPENED), (75, SUSPENDED), (125, RECOVERED)],
        _ck(MM),
    ),
]


@pytest.mark.parametrize("row", ROWS, ids=[row.row_id for row in ROWS])
def test_review_row_holds(row: _ReviewRow) -> None:
    result = evaluate(row.observations, P, row.end_ms)
    assert row.pick(result) == row.expected, f"{row.row_id}: {row.description}"
