"""Reference client for the live page, with fixed limits.

Two stores, two positions:
  view     the last authoritative Snapshot, replaced as a whole. S = its position
           (last_event_id)
  history  chart and log, rings of fixed size, filled from numbered events. p = its
           position; everything up to p was seen, without a gap

Rules:
  1. An event with a number up to S is an old fact: it goes into the history at once.
  2. An event beyond S waits in the staging area until a `state` reaches it. The
     staging area holds at most 256.
  3. Staging full: GET diagnostics, once. The new view is at least as far as every
     received event, so the staging area empties and the connection stays. If the
     snapshot cannot be had for any reason, the connection ends at once. Nothing more
     is read, the waiting events are dropped (the server has them), p stays, the page
     says "reconnecting".
  4. A view never goes backwards: a `state` or `clock` older than the shown one is
     ignored.
  5. Every break, every 204, every `resync` and every unexpected number: GET
     diagnostics first, then connect again after p.
  6. More missing than the rings can hold: begin behind the hole. The hole is loaded
     only when somebody looks at it.
  7. After a failed snapshot wait 1, 2, 4, up to 30 s with a little chance in it. One
     request per try, never one per event.
  8. Every event names its session. An event of another session ends the connection
     and is not stored.
  9. Doubles are recognised by `event_id <= p`. No set of seen numbers is kept.
"""

from __future__ import annotations

import collections
import http.client
import json
import random
import time

from ota_sim.api import contract_models as m

STAGE, POINTS, LOG, PAGE = 256, 1200, 500, 200
FIRST_WAIT, LONGEST_WAIT, ANSWER = 1.0, 30.0, 10.0  # seconds; ANSWER: one snapshot request


class Unavailable(Exception):
    """No authoritative snapshot now."""


class Client:
    def __init__(self, port: int, sid: object):
        self.port, self.sid, self.view, self.S, self.T, self.p, self.stage = (
            port,
            str(sid),
            None,
            0,
            -1,
            0,
            collections.deque(),
        )
        self.chart: collections.deque[tuple] = collections.deque(maxlen=POINTS)
        self.log: collections.deque[tuple] = collections.deque(maxlen=LOG)
        self.hole: tuple[int, int] | None = None
        self.done = False
        self.n = collections.Counter()
        self.most = collections.Counter()
        self.stale = False
        self.over = False
        self.why = ""
        self.waits: collections.deque[float] = collections.deque(maxlen=50)

    # ---- the authoritative state
    def get(self, path: str) -> tuple[int, object]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=ANSWER)
        try:
            c.request("GET", "/api/v1/sessions/" + self.sid + path)
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"null")
        finally:
            c.close()

    def show(self, d: dict) -> None:
        x = m.Snapshot.model_validate(d)
        if str(x.session.id) != self.sid or x.session.event_numbering != "public-1":
            raise RuntimeError("snapshot of another session or numbering")
        if (x.last_event_id, x.evaluated_sim_ms) < (self.S, self.T):
            self.n["older state ignored"] += 1
            return
        self.view, self.S, self.T = d, x.last_event_id, x.evaluated_sim_ms
        self.over = x.session.runner_state in ("FINISHED", "CANCELLED")
        while self.stage and self.stage[0]["event_id"] <= self.S:
            self.fact(self.stage.popleft())

    def recover(self) -> bool:
        """State first. True, or the page stays reconnecting: an old view is never current."""

        self.n["snapshot requests"] += 1
        self.stale = True
        try:
            code, d = self.get("/diagnostics")
            if code != 200:
                raise Unavailable(f"HTTP {code}")
            self.show(d)
            self.stale = False  # also right when the view did not change
        except (
            Unavailable,
            OSError,
            http.client.HTTPException,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
        ) as x:
            self.n["snapshot failed"] += 1
            self.why = type(x).__name__ + ": " + str(x)[:60]
            return False
        if self.S - self.p > POINTS:
            self.hole = (self.hole[0] if self.hole else self.p, self.S - POINTS)
            self.chart.clear()
            self.log.clear()
            self.stage.clear()
            self.p = self.S - POINTS  # numbers have no gaps, so this position is exact
        return True

    # ---- the history
    def fact(self, e: dict) -> None:
        assert e["event_id"] == self.p + 1
        self.p += 1
        self.log.append((e["event_id"], e["event_type"], e["sim_ms"]))
        x = e["sample"]
        if x:
            self.chart.append(
                (
                    x["source_sequence"],
                    x["source_sim_ms"],
                    x["retained_bytes"],
                    x["displayed_progress_pct"],
                    x["throughput_mbps"],
                )
            )
        self.most["chart"] = max(self.most["chart"], len(self.chart))
        self.most["log"] = max(self.most["log"], len(self.log))

    def event(self, e: dict) -> str | None:
        """None: go on. A word: the connection must end now."""

        n = e["event_id"]
        self.n["received"] += 1
        if str(e["session_id"]) != self.sid:
            return "foreign"
        if n <= self.p or (self.stage and n <= self.stage[-1]["event_id"]):
            self.n["doubles"] += 1
            return None
        if n != self.p + len(self.stage) + 1:
            return "hole"  # a number is missing: never guess
        m.Event.model_validate(e)
        if n <= self.S:
            self.fact(e)
            return None
        self.stage.append(e)
        self.most["staging"] = max(self.most["staging"], len(self.stage))
        if len(self.stage) < STAGE:
            return None
        self.n["staging full"] += 1
        if self.recover() and len(self.stage) < STAGE:
            return None
        self.drop()
        return "unavailable"

    def drop(self) -> None:
        """The server keeps every numbered event, so waiting ones may be forgotten."""

        self.stage.clear()
        self.stale = True

    def older(self, first: int, last: int) -> list[int]:
        """The lazy part: one page of the hole."""

        _, d = self.get(f"/events?limit={PAGE}&after_event_id={first}&up_to_event_id={last}")
        return [x["event_id"] for x in d["items"]]  # type: ignore[index]

    # ---- one connection
    def connect(
        self,
        limit: float = 60,
        cut=None,
        until=None,
        browser_id: int | None = None,
    ) -> str:
        """cut(kind, message) -> True: break right after this message.
        browser_id: a browser that reconnects by itself, with its header."""

        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=limit)
        self.n["connections"] += 1
        end = time.time() + limit
        try:
            headers = {} if browser_id is None else {"Last-Event-ID": str(browser_id)}
            c.request(
                "GET",
                f"/api/v1/sessions/{self.sid}/stream?numbering=public-1&after={self.p}",
                headers=headers,
            )
            r = c.getresponse()
            if r.status == 204:
                return "204"
            if r.status != 200:
                return str(r.status)
            cur: dict[str, str] = {}
            while time.time() < end:
                line = r.readline()
                if not line:
                    return "closed"
                line = line.decode().rstrip("\n")
                if line:
                    k, _, v = line.partition(": ")
                    cur[k] = v
                    continue
                k = cur.get("event")
                d = json.loads(cur["data"]) if k else None
                cur = {}
                if k is None:
                    continue
                self.n[k] += 1
                if cut and cut(k, d):
                    return "cut"
                if k == "session_event":
                    stop = self.event(d)
                    if stop:
                        self.stale = True
                        return stop
                if k == "state":
                    try:
                        self.show(d)
                        self.stale = False
                    except (ValueError, KeyError, TypeError, RuntimeError):
                        self.drop()
                        self.n["wrong state"] += 1
                        return "wrong state"
                if k == "clock" and d["last_event_id"] == self.S and d["sim_ms"] > self.T:
                    self.T = d["sim_ms"]
                    self.view = {
                        **self.view,
                        "evaluated_sim_ms": self.T,
                        "session": {
                            **self.view["session"],
                            "sim_ms": self.T,
                            "achieved_speed": d["achieved_speed"],
                        },
                        "evidence": {**self.view["evidence"], "age_ms": d["age_ms"]},
                    }
                if k in ("resync", "end"):
                    return k
                if until and until(self):
                    return "until"
            return "limit"
        except (http.client.HTTPException, OSError, ValueError) as x:
            self.stale = True
            return type(x).__name__
        finally:
            c.close()

    def finished(self) -> bool:
        return self.view is not None and self.over and self.p == self.S

    def run(self, limit: float = 60, **k) -> str:
        """State first, then the history. Failures wait longer; a success starts over."""

        end = time.time() + limit
        wait = FIRST_WAIT
        while time.time() < end:
            if self.recover():
                if self.finished():
                    self.done = True
                    return "end"
                before = (self.S, self.p)
                r = self.connect(limit=end - time.time(), **k)
                if r in ("cut", "until"):
                    return r
                if r == "end" and self.finished():
                    self.done = True
                    return "end"
                if r != "unavailable" and (self.S, self.p) > before:
                    wait = FIRST_WAIT
            self.stale = True
            self.waits.append(round(wait, 2))
            time.sleep(min(max(0, end - time.time()), wait * random.uniform(0.8, 1.2)))
            wait = min(LONGEST_WAIT, wait * 2)
        return "limit"
