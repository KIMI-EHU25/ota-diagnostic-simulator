"""Record real SSE streams once for the TypeScript live-client replay tests.

Run from the repository root with a disposable database:

    ./scripts/test-db.sh uv run --frozen python frontend/tests/fixtures/record_live_streams.py

Reads the real API on a free loopback port: two instant scenarios, one normal-speed
session with pause/resume/speed change, the three sessions of a 50% bundle through the
common stop to the end, the same normal session after a backend restart, and one
keepalive from a created session.  Writes the raw SSE message blocks (event, id, data)
to live/live-streams.json.  No value is typed by hand.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx

OUT = Path(__file__).with_name("live") / "live-streams.json"
INSTANT = ("missing_telemetry",)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Reader(threading.Thread):
    def __init__(self, base: str, sid: str, after: int = 0) -> None:
        super().__init__(daemon=True)
        self.url = f"{base}/sessions/{sid}/stream"
        self.after = after
        self.messages: list[dict[str, object]] = []
        self.stop = False
        self.error: str | None = None
        self.ended = threading.Event()

    def run(self) -> None:
        try:
            with httpx.stream("GET", self.url, params={"after": self.after}, timeout=httpx.Timeout(90.0, read=90.0)) as r:
                block: dict[str, str] = {}
                for line in r.iter_lines():
                    if line == "":
                        if block:
                            self.messages.append({
                                "event": block.get("event"),
                                "id": block.get("id"),
                                "data": json.loads(block["data"]) if "data" in block else None,
                            })
                            block = {}
                            if self.stop:
                                break
                        continue
                    field, _, value = line.partition(":")
                    block[field] = value.removeprefix(" ")
        except Exception as exc:  # the recording stops with a closed reader
            if not self.stop:
                self.error = type(exc).__name__
        finally:
            self.ended.set()

    def wait_for(self, predicate, timeout: float = 40.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if any(predicate(m["event"], m["data"]) for m in self.messages):
                return True
            if self.ended.is_set():
                return False
            time.sleep(0.05)
        return False


def main() -> int:
    for command in (["bootstrap"], ["migrate"], ["seed"]):
        subprocess.run([sys.executable, "-m", "ota_sim.manage", *command], check=True)
    port = free_port()
    base = f"http://127.0.0.1:{port}/api/v1"

    def start_server() -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "ota_sim.api.app:app", "--host", "127.0.0.1", "--port", str(port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(150):
            try:
                if httpx.get(f"{base}/health/ready", timeout=1.0).status_code == 200:
                    return proc
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        raise RuntimeError("server did not become ready")

    server = start_server()
    try:
        with httpx.Client(base_url=base, timeout=30.0) as c:
            scenarios = {s["slug"]: s["id"] for s in c.get("/scenarios").json()["items"]}

            def vehicle() -> str:
                return str(c.post("/vehicles", json={
                    "synthetic_code": f"SYN-LIVE-{uuid.uuid4().hex[:8]}",
                    "profile": "synthetic-sedan-lr-v1",
                    "last_confirmed_version": "SYN-1.4.0",
                }).json()["id"])

            def session(scenario: str, speed: object) -> str:
                r = c.post("/sessions", json={
                    "vehicle_id": vehicle(), "scenario_id": scenarios[scenario],
                    "target_version": "SYN-1.5.0", "speed": speed,
                })
                if r.status_code not in (200, 201):
                    raise RuntimeError(f"create {scenario}: {r.status_code} {r.text}")
                return str(r.json()["id"])

            recorded: list[dict[str, object]] = []

            def add(name: str, sid: str, messages: list[dict[str, object]]) -> None:
                recorded.append({"name": name, "session_id": sid, "messages": messages})
                print(name, len(messages), "messages", flush=True)

            # Two instant scenarios: healthy and the silent vehicle.
            for name in INSTANT:
                sid = session(name, "instant")
                c.post(f"/sessions/{sid}/start").raise_for_status()
                reader = Reader(base, sid)
                reader.start()
                reader.join(60)
                assert reader.ended.is_set() and reader.error is None, reader.error
                assert reader.messages[-1]["event"] == "end"
                add(name, sid, reader.messages)

            # Normal speed from the first second: pause, resume, change speed.
            sid = session("healthy", 10)
            c.post(f"/sessions/{sid}/start").raise_for_status()
            reader = Reader(base, sid)
            reader.start()
            time.sleep(1.6)
            c.post(f"/sessions/{sid}/pause").raise_for_status()
            reader.wait_for(lambda k, d: k == "state" and d["session"]["runner_state"] == "OPERATOR_PAUSED", 10)
            time.sleep(0.4)
            c.post(f"/sessions/{sid}/resume").raise_for_status()
            time.sleep(0.4)
            c.patch(f"/sessions/{sid}/speed", json={"speed": 120}).raise_for_status()
            time.sleep(1.0)
            reader.stop = True
            reader.join(5)
            add("normal speed, pause, resume, speed change", sid, reader.messages)

            # The three sessions of a bundle, to the common stop and on to the end.
            created = c.post("/comparisons/50", json={"speed": 120}, headers={"Idempotency-Key": "r15-note1-record-0001"})
            created.raise_for_status()
            ids = [str(x) for x in created.json()["session_ids"]]
            readers = []
            for i in ids:
                c.post(f"/sessions/{i}/start").raise_for_status()
                r = Reader(base, i)
                r.start()
                readers.append(r)

            def at_barrier(r: Reader) -> bool:
                return any(
                    m["event"] == "state" and m["data"]["session"]["runner_state"] == "OPERATOR_PAUSED"
                    for m in r.messages
                )
            end = time.monotonic() + 30
            while time.monotonic() < end and not all(at_barrier(r) for r in readers):
                time.sleep(0.05)
            assert all(at_barrier(r) for r in readers), "bundle did not reach the common stop"
            for i in ids:
                c.post(f"/sessions/{i}/resume").raise_for_status()
            for i, r in enumerate(readers):
                r.join(40)
                assert r.ended.is_set(), i
                add(f"bundle {i}", ids[i], r.messages)

            # The same kind of session after the backend is killed and started again.
            sid = session("healthy", 10)
            c.post(f"/sessions/{sid}/start").raise_for_status()
            before = Reader(base, sid)
            before.start()
            time.sleep(1.2)
            before.stop = True
            before.join(5)
            server.terminate()
            server.wait(timeout=10)
            server = start_server()
            after = Reader(base, sid, after=0)
            after.start()
            after.wait_for(lambda k, d: k == "state" and d["session"]["runner_state"] == "RESTART_PAUSED", 20)
            time.sleep(0.5)
            after.stop = True
            after.join(10)
            add("after a restart", sid, after.messages)

            # One keepalive: a created session stays silent for 15 seconds.
            sid = session("healthy", 1)
            quiet = Reader(base, sid)
            quiet.start()
            quiet.wait_for(lambda k, d: k == "keepalive", 25)
            quiet.stop = True
            quiet.join(10)
            add("one keepalive", sid, quiet.messages)

        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps({"format": "ota-live-recording/2", "engine": "v0.2.0-beta.2", "scenarios": recorded}, ensure_ascii=False, separators=(",", ":")) + "\n")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


if __name__ == "__main__":
    raise SystemExit(main())
