"""Record real SSE streams once for the TypeScript live-client replay tests.

Run from the repository root with a disposable database, e.g.

    ./scripts/test-db.sh uv run --frozen python frontend/tests/fixtures/record_live_streams.py

It starts the real API on a free loopback port, starts one instant session per
scenario, reads the stream from after=0 until its `end`, and writes the raw SSE
message blocks (event, id, data) to live-streams.json.  No value is typed by hand.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx

OUT = Path(__file__).with_name("live") / "live-streams.json"
SCENARIOS = ("healthy", "actual_stall", "stale_display", "missing_telemetry")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def main() -> int:
    for command in (["bootstrap"], ["migrate"], ["seed"]):
        subprocess.run([sys.executable, "-m", "ota_sim.manage", *command], check=True)
    port = free_port()
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "ota_sim.api.app:app", "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        base = f"http://127.0.0.1:{port}/api/v1"
        with httpx.Client(base_url=base, timeout=30.0) as c:
            for _ in range(100):
                try:
                    if c.get("/health/ready").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError("server did not become ready")
            scenarios = {s["slug"]: s["id"] for s in c.get("/scenarios").json()["items"]}
            recorded = []
            for name in SCENARIOS:
                vehicle = c.post("/vehicles", json={
                    "synthetic_code": f"SYN-LIVE-{uuid.uuid4().hex[:8]}",
                    "profile": "synthetic-sedan-lr-v1",
                    "last_confirmed_version": "SYN-1.4.0",
                }).json()["id"]
                created = c.post("/sessions", json={
                    "vehicle_id": vehicle,
                    "scenario_id": scenarios[name],
                    "target_version": "SYN-1.5.0",
                    "speed": "instant",
                })
                if created.status_code not in (200, 201):
                    raise RuntimeError(f"create {name}: {created.status_code} {created.text}")
                sid = created.json()["id"]
                c.post(f"/sessions/{sid}/start").raise_for_status()
                messages = []
                with c.stream("GET", f"/sessions/{sid}/stream", params={"after": 0}, timeout=httpx.Timeout(60.0, read=60.0)) as r:
                    r.raise_for_status()
                    block: dict[str, str] = {}
                    for line in r.iter_lines():
                        if line == "":
                            if block:
                                event = block.get("event")
                                data = json.loads(block["data"]) if "data" in block else None
                                messages.append({"event": event, "id": block.get("id"), "data": data})
                                block = {}
                            continue
                        field, _, value = line.partition(":")
                        block[field] = value.removeprefix(" ")
                recorded.append({"name": name, "scenario_slug": name, "session_id": sid, "messages": messages})
                print(name, len(messages), "messages")
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps({"format": "ota-live-recording/1", "engine": "v0.2.0-beta.2", "scenarios": recorded}, ensure_ascii=False, separators=(",", ":")) + "\n")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


if __name__ == "__main__":
    raise SystemExit(main())
