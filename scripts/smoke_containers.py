#!/usr/bin/env python3
"""Start the containers from a clean copy of the last commit and check what they promise.

    python3 scripts/smoke_containers.py

Needs git, Docker with Compose and Python 3.12 or newer, nothing else.  It uses a Compose
project and a data volume of its own and removes both at the end, so a project that you
started yourself keeps its data.  Its ports must be free: 5173 and 8000, or OTA_PAGE_PORT
and OTA_API_PORT.  Every check prints one line; one failed check makes the exit status 1.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROJECT = f"ota-smoke-{os.getpid()}"
PAGE_PORT = int(os.environ.get("OTA_PAGE_PORT") or 5173)
API_PORT = int(os.environ.get("OTA_API_PORT") or 8000)
PAGE = f"http://localhost:{PAGE_PORT}"
API = f"http://localhost:{API_PORT}"
# The exit status of a program that Docker had to kill after its grace period.
KILLED = 137
BARRIER_SIM_MS = 640_000
SERVICES = ("postgres", "prepare-database", "backend", "page")
LOG_LIMIT = {"Type": "json-file", "Config": {"max-file": "5", "max-size": "10m"}}

failures: list[str] = []
began = time.monotonic()


def check(ok: bool, what: str) -> None:
    print(f"[{time.monotonic() - began:5.1f} s] {'ok    ' if ok else 'FAILED'} {what}", flush=True)
    if not ok:
        failures.append(what)


class Stack:
    """The Compose project of this run, in a clean copy of the repository."""

    def __init__(self, copy: Path) -> None:
        self.copy = copy
        # Only what Compose needs, so that no OTA_* setting of this shell gets inside.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("OTA_")}
        self.env |= {
            "COMPOSE_PROJECT_NAME": PROJECT,
            "OTA_PAGE_PORT": str(PAGE_PORT),
            "OTA_API_PORT": str(API_PORT),
        }

    def run(self, *command: str, must: bool = True) -> str:
        done = subprocess.run(
            command, cwd=self.copy, env=self.env, capture_output=True, text=True, timeout=400
        )
        if must and done.returncode != 0:
            raise RuntimeError(f"{' '.join(command)}\n{done.stdout[-3000:]}{done.stderr[-3000:]}")
        return done.stdout

    def compose(self, *arguments: str, must: bool = True) -> str:
        return self.run("docker", "compose", *arguments, must=must)

    def up(self, *arguments: str) -> None:
        # Comes back when the database, the backend and the page are healthy.
        self.compose("up", "--detach", "--wait", *arguments)

    def inspect(self, service: str) -> dict[str, Any]:
        names = self.compose("ps", "--all", "--quiet", service).split()
        check(len(names) == 1, f"{service}: exactly one container")
        return json.loads(self.run("docker", "inspect", names[0]))[0]


def call(method: str, url: str, body: Any = None, **headers: str) -> tuple[int, bytes]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("content-type", "application/json")
    for name, value in headers.items():
        request.add_header(name.replace("_", "-"), value)
    try:
        with urllib.request.urlopen(request, timeout=15) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (OSError, http.client.HTTPException):
        return 0, b""


def wait_for(what: str, ready: Any, seconds: float = 60) -> None:
    limit = time.monotonic() + seconds
    while time.monotonic() < limit:
        if ready():
            check(True, what)
            return
        time.sleep(0.2)
    check(False, f"{what} (waited {seconds:.0f} s)")


def answers(url: str) -> bool:
    return call("GET", url)[0] == 200


def sessions(ids: list[str]) -> list[dict[str, Any]]:
    """The sessions as a technician sees them, through the address of the page."""

    found = [call("GET", f"{PAGE}/api/v1/sessions/{item}") for item in ids]
    return [json.loads(body) if status == 200 else {} for status, body in found]


def command(ids: list[str], name: str) -> None:
    for item in ids:
        status, body = call("POST", f"{PAGE}/api/v1/sessions/{item}/{name}")
        if status != 200:
            check(False, f"{name} answers 200, not {status}: {body[:200]!r}")


def set_speed(ids: list[str], speed: Any) -> None:
    for item in ids:
        call("PATCH", f"{PAGE}/api/v1/sessions/{item}/speed", {"speed": speed})


def check_pins(stack: Stack) -> None:
    images = re.findall(r"^\s+image: (\S+)", (stack.copy / "compose.yaml").read_text(), re.M)
    for file in sorted((stack.copy / "docker").glob("*.Dockerfile")):
        lines = re.findall(r"^FROM (\S+)(?: AS (\S+))?", file.read_text(), re.M)
        stages = {name for _, name in lines}
        images += [image for image, _ in lines if image not in stages]
    unpinned = [image for image in images if not re.search(r":\S+@sha256:[0-9a-f]{64}$", image)]
    check(len(images) >= 4 and not unpinned, f"every base image has tag and digest {unpinned}")


def check_file(stack: Stack) -> None:
    """What compose.yaml asks for.  Docker silently drops a port on an internal network, so a
    published database would not show at the running container."""

    services = json.loads(stack.compose("config", "--format", "json"))["services"]
    ports = {
        name: [f"{port.get('host_ip', '*')}:{port.get('published')}" for port in item["ports"]]
        for name, item in services.items()
        if item.get("ports")
    }
    expected = {"backend": [f"127.0.0.1:{API_PORT}"], "page": [f"127.0.0.1:{PAGE_PORT}"]}
    check(ports == expected, f"compose.yaml publishes only page and API, on 127.0.0.1: {ports}")
    loops = [name for name, item in services.items() if item.get("restart", "no") != "no"]
    check(not loops, f"compose.yaml starts nothing again by itself {loops}")


def check_logs(stack: Stack) -> None:
    for service in SERVICES:
        limit = stack.inspect(service)["HostConfig"]["LogConfig"]
        check(limit == LOG_LIMIT, f"{service}: at most five log files of 10 MiB {limit}")


def check_isolation(stack: Stack) -> None:
    for service in ("postgres", "backend", "page"):
        details = stack.inspect(service)
        published = [
            f"{item['HostIp']}:{item['HostPort']}"
            for items in (details["NetworkSettings"]["Ports"] or {}).values()
            for item in items or []
        ]
        allowed = {"postgres": [], "backend": [f"127.0.0.1:{API_PORT}"]}.get(
            service, [f"127.0.0.1:{PAGE_PORT}"]
        )
        check(published == allowed, f"{service}: published on {published or 'nothing'}")
        check(details["HostConfig"]["RestartPolicy"]["Name"] in ("", "no"), f"{service}: no loop")

        table = stack.run("docker", "top", details["Id"], "-eo", "uid,pid,args").splitlines()[1:]
        processes = [line.split(None, 2) for line in table]
        # The health check of PostgreSQL comes and goes; the server itself must not be root.
        roots = [row[2] for row in processes if row[0] == "0" and "pg_isready" not in row[2]]
        check(bool(processes) and not roots, f"{service}: no program runs as root {roots}")

        if service == "postgres":
            continue
        variables = details["Config"]["Env"]
        secret = [
            item.split("=")[0]
            for item in variables
            if re.search(r"ota_owner|//postgres:|_ADMIN_|_OWNER_|BOOTSTRAP|MIGRATION", item)
        ]
        check(not secret, f"{service}: no administrator or owner access {secret}")
        check(
            not any(item.startswith("OTA_EVALUATOR_TOKEN") for item in variables),
            f"{service}: no evaluator token",
        )
        if service == "backend":
            programs = [
                row[2]
                for row in processes
                if "docker-init" not in row[2] and "/health/ready" not in row[2]
            ]
            check(len(programs) == 1, f"backend: one process, found {len(programs)}")
            check("--reload" not in " ".join(programs), "backend: no reload mode")
        else:
            # By address, not by name: a name that is unknown proves less.
            networks = stack.inspect("postgres")["NetworkSettings"]["Networks"].values()
            address = next(iter(networks))["IPAddress"]
            code = (
                f"const s = require('net').connect(5432, '{address}');"
                "s.on('connect', () => process.exit(0)).on('error', () => process.exit(3));"
                "s.setTimeout(2000, () => process.exit(3))"
            )
            reached = stack.compose("exec", "-T", "page", "sh", "-c", f'node -e "{code}"; echo $?')
            check(reached.strip() == "3", "page: cannot reach the database")


def check_paused(ids: list[str], before: list[dict[str, Any]], cause: str) -> None:
    now = sessions(ids)
    states = sorted({str(item.get("runner_state")) for item in now})
    check(states == ["RESTART_PAUSED"], f"after {cause}: sessions wait for a person {states}")
    pairs = zip(now, before, strict=True)
    lost = [new.get("id") for new, old in pairs if new.get("sim_ms", -1) < old["sim_ms"]]
    check(not lost, f"after {cause}: no simulated second is lost")
    time.sleep(1.5)
    later = sessions(ids)
    check([i.get("sim_ms") for i in now] == [i.get("sim_ms") for i in later], "they stand still")


def run_sessions(ids: list[str]) -> list[dict[str, Any]]:
    command(ids, "resume")
    now = sessions(ids)
    check(all(i.get("runner_state") == "RUNNING" for i in now), "a person resumes, all three run")
    return now


def scenario(stack: Stack) -> None:
    check_pins(stack)
    check_file(stack)
    if failures:
        raise RuntimeError("the files are wrong, nothing was started")
    started = time.monotonic()
    stack.up("--build")
    check(True, f"docker compose up --build: {time.monotonic() - started:.0f} s")
    wait_for("the page answers", lambda: answers(PAGE), 30)
    check(b"live comparison" in call("GET", PAGE)[1], f"{PAGE} opens the live comparison")
    check(answers(f"{API}/docs"), f"{API}/docs")
    check(answers(f"{API}/api/v1/health/ready"), f"{API}/api/v1/health/ready")
    versions = stack.run("scripts/check-versions.sh", "--containers", must=False)
    print(versions, end="")
    check(versions.count(" ok\n") == 5, "five versions inside the containers")
    check_logs(stack)
    check_isolation(stack)

    status, body = call(
        "POST", f"{PAGE}/api/v1/comparisons/50", {"speed": 120}, Idempotency_Key=str(uuid.uuid4())
    )
    check(status in (200, 201), f"a comparison through the address of the page: {status}")
    ids: list[str] = json.loads(body)["session_ids"]
    truth = call("GET", f"{PAGE}/api/v1/sessions/{ids[0]}/ground-truth")[0]
    check(truth == 403, f"the ground truth is closed: {truth}")
    command(ids, "start")
    wait_for(
        "all three stop 600 s after the start of the download",
        lambda: all(
            (i.get("pause_reason"), i.get("sim_ms")) == ("BARRIER", BARRIER_SIM_MS)
            for i in sessions(ids)
        ),
    )

    set_speed(ids, 1)
    before = run_sessions(ids)
    # A clean stop while a page is connected to an open stream.
    stream = http.client.HTTPConnection("localhost", PAGE_PORT, timeout=30)
    stream.request("GET", f"/api/v1/sessions/{ids[0]}/stream")
    check(bool(stream.getresponse().readline()), "a stream is open")
    started = time.monotonic()
    stack.compose("stop", "backend")
    seconds = time.monotonic() - started
    stream.close()
    status = stack.inspect("backend")["State"]["ExitCode"]
    check(status != KILLED and seconds < 20, f"backend ends by itself: {seconds:.1f} s, {status}")
    log = stack.compose("logs", "--no-color", "backend")
    check("Application shutdown complete." in log, "backend says that it has ended")
    stack.up()
    check_paused(ids, before, "a stop")

    before = run_sessions(ids)
    stack.compose("kill", "backend")
    stack.up()
    check_paused(ids, before, "a killed backend")

    before = run_sessions(ids)
    stack.compose("kill", "postgres")
    wait_for("without a database not ready", lambda: not answers(f"{API}/api/v1/health/ready"), 15)
    check(answers(f"{API}/api/v1/health/live"), "but the backend is alive")
    stack.up()
    wait_for("ready again", lambda: answers(f"{API}/api/v1/health/ready"), 30)
    check_paused(ids, before, "a killed database")

    stack.compose("down")
    stack.up()
    check_paused(ids, before, "down and up")
    set_speed(ids, "instant")
    command(ids, "resume")
    wait_for(
        "all three end",
        lambda: all(i.get("runner_state") == "FINISHED" for i in sessions(ids)),
    )
    outcomes = sorted(str(i.get("observed_outcome")) for i in sessions(ids))
    check(outcomes == ["COMPLETED", "FAILED", "UNCONFIRMED"], f"three outcomes: {outcomes}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="ota-smoke-") as folder:
        stack = Stack(Path(folder) / "copy")
        subprocess.run(["git", "clone", "--quiet", str(ROOT), str(stack.copy)], check=True)
        try:
            scenario(stack)
        except (RuntimeError, KeyError, ValueError, subprocess.TimeoutExpired) as error:
            check(False, f"stopped early: {type(error).__name__}: {error}")
        finally:
            if failures:
                print(stack.compose("ps", "--all", must=False))
                print(stack.compose("logs", "--no-color", "--tail", "30", must=False))
            # This run's own project only: its containers, networks, volume and built images.
            stack.compose("down", "--volumes", "--rmi", "local", "--timeout", "20", must=False)
    seconds = time.monotonic() - began
    if failures:
        print(f"{len(failures)} checks FAILED in {seconds:.0f} s:", *failures, sep="\n  ")
        return 1
    print(f"all checks passed in {seconds:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
