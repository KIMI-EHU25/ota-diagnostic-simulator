"""Replay the recorded streams through the Python reference client.

Run from the repository root:

    uv run --frozen python frontend/tests/fixtures/live_reference.py

Writes live/live-expected.json: after the initial state and after every recorded
message, the view digest, both positions, staging, chart, log, hole, stale and over.
The TypeScript test compares the TypeScript client to these states one by one.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "backend"))
from tests.live_client import Client  # noqa: E402

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "live" / "live-streams.json"
EXPECTED = HERE / "live" / "live-expected.json"


def normal(value: object) -> object:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: normal(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normal(v) for v in value]
    return value


def digest(value: object) -> str | None:
    if value is None:
        return None
    raw = json.dumps(normal(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def state(c: Client) -> dict[str, object]:
    return {
        "viewHash": digest(c.view),
        "S": c.S,
        "T": c.T,
        "p": c.p,
        "stage": [e["event_id"] for e in c.stage],
        "chartHash": digest([list(x) for x in c.chart]),
        "chartLength": len(c.chart),
        "logHash": digest([list(x) for x in c.log]),
        "logLength": len(c.log),
        "hole": list(c.hole) if c.hole is not None else None,
        "stale": c.stale,
        "over": c.over,
    }


def replay(scenario: dict[str, object]) -> list[dict[str, object]]:
    c = Client(0, scenario["session_id"])
    out = [state(c)]
    for message in scenario["messages"]:  # type: ignore[index]
        kind = message["event"]
        data = message["data"]
        if kind == "session_event":
            if c.event(data):
                c.stale = True
        elif kind == "state":
            try:
                c.show(data)
                c.stale = False
            except (ValueError, KeyError, TypeError, RuntimeError):
                c.drop()
        elif kind == "clock":
            if data["last_event_id"] == c.S and data["sim_ms"] > c.T:
                c.T = data["sim_ms"]
                assert c.view is not None
                c.view = {
                    **c.view,
                    "evaluated_sim_ms": c.T,
                    "session": {
                        **c.view["session"],
                        "sim_ms": c.T,
                        "achieved_speed": data["achieved_speed"],
                    },
                    "evidence": {**c.view["evidence"], "age_ms": data["age_ms"]},
                }
        elif kind == "resync":
            c.stale = True
        out.append(state(c))
    return out


def main() -> int:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    expected = []
    for scenario in fixture["scenarios"]:
        states = replay(scenario)
        expected.append({"name": scenario["name"], "session_id": scenario["session_id"], "states": states})
        last = states[-1]
        print(scenario["name"], "messages", len(scenario["messages"]), "states", len(states), "p", last["p"], "S", last["S"], "stale", last["stale"])
    EXPECTED.write_text(json.dumps({"format": "ota-live-expected/1", "scenarios": expected}, separators=(",", ":")) + "\n", encoding="utf-8")
    print(EXPECTED.name, EXPECTED.stat().st_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
