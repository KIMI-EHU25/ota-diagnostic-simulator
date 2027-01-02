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
from concurrent.futures import ThreadPoolExecutor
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
# What each container may know and as whom it runs; docs/containers.md promises both.
PASSWORDS = {
    "postgres": {"ADMIN"},
    "prepare-database": {"ADMIN", "OWNER", "APP", "TECHNICIAN"},
    "backend": {"APP", "TECHNICIAN"},
    "page": set(),
}
USERS = {"backend": "10001", "page": "1000"}
NETWORKS = {
    "postgres": {"database"},
    "prepare-database": {"database"},
    "backend": {"database", "page"},
    "page": {"page"},
}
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


def base_images(stack: Stack) -> list[str]:
    images = re.findall(r"^\s+image: (\S+)", (stack.copy / "compose.yaml").read_text(), re.M)
    for file in sorted((stack.copy / "docker").glob("*.Dockerfile")):
        lines = re.findall(r"^FROM (\S+)(?: AS (\S+))?", file.read_text(), re.M)
        stages = {name for _, name in lines}
        images += [image for image, _ in lines if image not in stages]
    return images


def check_pins(images: list[str]) -> None:
    unpinned = [image for image in images if not re.search(r":\S+@sha256:[0-9a-f]{64}$", image)]
    check(len(images) >= 4 and not unpinned, f"every base image has tag and digest {unpinned}")


def platforms(stack: Stack, image: str) -> set[str] | None:
    """The processors behind a digest, or None when the registry does not answer."""

    command = ("docker", "buildx", "imagetools", "inspect", "--raw", image)
    for _ in range(2):
        answer = stack.run(*command, must=False)
        if answer.strip():
            found = json.loads(answer).get("manifests", [])
            return {item.get("platform", {}).get("architecture", "") for item in found}
    return None


def check_platforms(image: str, found: set[str] | None) -> None:
    name = image.split("@")[0]
    if found is None:
        print(f"           NOT CHECKED, the registry does not answer: platforms of {name}")
        return
    check({"amd64", "arm64"} <= found, f"{name}: the digest is for arm64 and x86-64")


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


def check_logs(details: dict[str, dict[str, Any]]) -> None:
    for service, item in details.items():
        limit = item["HostConfig"]["LogConfig"]
        check(limit == LOG_LIMIT, f"{service}: at most five log files of 10 MiB {limit}")


def check_knowledge(stack: Stack, details: dict[str, dict[str, Any]]) -> None:
    """Which of the four passwords stand anywhere in the settings of a container."""

    settings = json.loads(stack.compose("config", "--format", "json"))["services"]
    known = settings["prepare-database"]["environment"]
    for service, item in details.items():
        config = json.dumps(item["Config"])
        found = {
            name
            for name in PASSWORDS["prepare-database"]
            if known[f"OTA_DB_{name}_PASSWORD"] in config
        }
        check(found == PASSWORDS[service], f"{service}: knows the passwords {sorted(found)}")
        # The backend has the setting, and it is empty.
        token = re.search(r"OTA_EVALUATOR_TOKEN=[^\"]", config)
        check(token is None, f"{service}: no evaluator token")


def check_networks(stack: Stack, details: dict[str, dict[str, Any]]) -> None:
    for service, item in details.items():
        networks = {
            name.removeprefix(f"{PROJECT}_") for name in item["NetworkSettings"]["Networks"]
        }
        check(networks == NETWORKS[service], f"{service}: in the networks {sorted(networks)}")
    network = json.loads(stack.run("docker", "network", "inspect", f"{PROJECT}_database"))[0]
    # The second column is the destination; zeros are the way to everywhere else.
    routes = stack.compose("exec", "-T", "postgres", "cat", "/proc/net/route").splitlines()[1:]
    ways_out = [line for line in routes if line.split()[1] == "00000000"]
    check(network["Internal"] and not ways_out, "the network of the database has no way out")

    # By address, not by name: a name that is unknown proves less.
    address = next(iter(details["postgres"]["NetworkSettings"]["Networks"].values()))["IPAddress"]
    code = (
        f"const s = require('net').connect(5432, '{address}');"
        "s.on('connect', () => process.exit(0)).on('error', () => process.exit(3));"
        "s.setTimeout(2000, () => process.exit(3))"
    )
    reached = stack.compose("exec", "-T", "page", "sh", "-c", f'node -e "{code}"; echo $?')
    check(reached.strip() == "3", "page: cannot reach the database")


def check_hardening(stack: Stack, details: dict[str, dict[str, Any]]) -> None:
    for service in ("prepare-database", "backend", "page"):
        host = details[service]["HostConfig"]
        check(host["ReadonlyRootfs"], f"{service}: read-only file system")
        dropped = host["CapDrop"] == ["ALL"] and not host["CapAdd"] and not host["Privileged"]
        check(dropped, f"{service}: no Linux capabilities")
        check("no-new-privileges:true" in (host["SecurityOpt"] or []), f"{service}: no new rights")
    # The same from inside the two that are running: what the kernel says, and a real attempt
    # to write where everybody may write.
    look = "grep -E '^(CapBnd|NoNewPrivs)' /proc/self/status; touch /tmp/try 2>&1"
    for service in ("backend", "page"):
        inside = stack.compose("exec", "-T", service, "sh", "-c", look, must=False).split()
        capabilities = inside[1:2] == ["0" * 16]
        ok = capabilities and inside[3:4] == ["1"] and "Read-only" in inside
        check(ok, f"{service}: the same seen from inside")


def check_documents() -> None:
    """Technician, lab and evaluation: three documents, each with a program of its own."""

    programs = set()
    for name, title in (
        ("live", "live comparison"),
        ("lab", "lab"),
        ("evaluation", "evaluation"),
    ):
        status, body = call("GET", f"{PAGE}/{name}.html")
        html = body.decode(errors="replace")
        right = status == 200 and f"<title>OTA Diagnostic Simulator — {title}</title>" in html
        check(right, f"{name}.html is the document of its own: {status}")
        files = re.findall(r'(?:src|href)="\./(assets/[^"]+)"', html)
        missing = [file for file in files if not answers(f"{PAGE}/{file}")]
        check(len(files) >= 2 and not missing, f"{name}.html: its files are there {missing}")
        programs.add(next(iter(re.findall(r'<script[^>]+src="([^"]+)"', html)), name))
    check(len(programs) == 3, "three start files")
    check(call("GET", PAGE)[1] == call("GET", f"{PAGE}/live.html")[1], f"{PAGE} opens live.html")
    check(call("GET", f"{PAGE}/nothing.html")[0] == 404, "an unknown address is 404")


def check_contents(stack: Stack) -> None:
    names = " -o ".join(f"-name '{name}'" for name in ("test", "tests*", "e2e*", "recording"))
    look = f"find . \\( -name node_modules -o -name .venv \\) -prune -o \\( {names} \\) -print"
    for service in ("backend", "page"):
        found = stack.compose("exec", "-T", service, "sh", "-c", look).split()
        check(not found, f"{service}: no tests and no recording in the image {found}")
    status = call("GET", f"{PAGE}/recording/part-1.json")[0]
    check(status == 404, f"the page has no recorded demo: {status}")


def check_isolation(stack: Stack) -> None:
    details = {service: stack.inspect(service) for service in SERVICES}
    prepared = details["prepare-database"]["State"]
    ended = (prepared["Status"], prepared["ExitCode"]) == ("exited", 0)
    check(ended, f"prepare-database: has ended {prepared['Status']}")
    check_logs(details)
    check_knowledge(stack, details)
    check_networks(stack, details)
    check_hardening(stack, details)
    check_contents(stack)
    for service in ("postgres", "backend", "page"):
        item = details[service]
        published = [
            f"{port['HostIp']}:{port['HostPort']}"
            for ports in (item["NetworkSettings"]["Ports"] or {}).values()
            for port in ports or []
        ]
        allowed = {"postgres": [], "backend": [f"127.0.0.1:{API_PORT}"]}.get(
            service, [f"127.0.0.1:{PAGE_PORT}"]
        )
        check(published == allowed, f"{service}: published on {published or 'nothing'}")
        check(item["HostConfig"]["RestartPolicy"]["Name"] in ("", "no"), f"{service}: no loop")

        table = stack.run("docker", "top", item["Id"], "-eo", "uid,pid,args").splitlines()[1:]
        processes = [line.split(None, 2) for line in table]
        # The health check of PostgreSQL comes and goes; the server itself must not be root.
        users = {row[0] for row in processes if "pg_isready" not in row[2]}
        right = users == {USERS[service]} if service in USERS else bool(users) and "0" not in users
        check(right, f"{service}: does not run as root, users {sorted(users)}")
        if service == "backend":
            programs = [
                row[2]
                for row in processes
                if "docker-init" not in row[2] and "/health/ready" not in row[2]
            ]
            check(len(programs) == 1, f"backend: one process, found {len(programs)}")
            check("--reload" not in " ".join(programs), "backend: no reload mode")


def check_lab() -> None:
    """One session by the requests of the lab, through the address of the page."""

    base = f"{PAGE}/api/v1"
    scenarios = json.loads(call("GET", f"{base}/scenarios?limit=200")[1])["items"]
    preset = next(item["id"] for item in scenarios if item["slug"] == "healthy")
    code = f"SYN-{uuid.uuid4().hex[:10].upper()}"
    vehicle = {"synthetic_code": code, "profile": "synthetic-sedan-lr-v1"}
    status, body = call(
        "POST", f"{base}/vehicles", vehicle | {"last_confirmed_version": "SYN-1.4.0"}
    )
    wanted = {"vehicle_id": json.loads(body).get("id"), "scenario_id": preset, "seed": 42}
    status, body = call(
        "POST", f"{base}/sessions", wanted | {"target_version": "SYN-1.5.0", "speed": "instant"}
    )
    check(status == 201, f"the lab makes a session: {status}")
    made = [json.loads(body).get("id", "")]
    command(made, "start")
    wait_for(
        "the session of the lab ends, completed",
        lambda: sessions(made)[0].get("observed_outcome") == "COMPLETED",
    )


def start_second_backend(stack: Stack) -> subprocess.Popen[str]:
    return subprocess.Popen(
        ("docker", "compose", "run", "--rm", "--no-deps", "backend"),
        cwd=stack.copy,
        env=stack.env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def check_second_backend(second: subprocess.Popen[str], ids: list[str]) -> None:
    """It finds the lock taken, ends after 20 s and leaves the running sessions alone."""

    try:
        said = second.communicate(timeout=40)[0]
    except subprocess.TimeoutExpired:
        second.kill()
        said = "nothing, it is still running"
    ended = second.returncode == 2 and "another owner holds" in said
    check(ended, f"a second backend ends by itself: {(said.strip().splitlines() or [''])[-1]}")
    states = {str(item.get("runner_state")) for item in sessions(ids)}
    check(states == {"RUNNING"}, f"and changes nothing: {sorted(states)}")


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
    images = base_images(stack)
    check_pins(images)
    check_file(stack)
    if failures:
        raise RuntimeError("the files are wrong, nothing was started")
    started = time.monotonic()
    # The registry is asked while the images are built, because it can be slow.
    with ThreadPoolExecutor() as pool:
        asked = [pool.submit(platforms, stack, image) for image in images]
        stack.up("--build")
    check(True, f"docker compose up --build: {time.monotonic() - started:.0f} s")
    for image, answer in zip(images, asked, strict=True):
        check_platforms(image, answer.result())
    wait_for("the page answers", lambda: answers(PAGE), 30)
    check_documents()
    check(answers(f"{API}/docs"), f"{API}/docs")
    check(answers(f"{API}/api/v1/health/ready"), f"{API}/api/v1/health/ready")
    versions = stack.run("scripts/check-versions.sh", "--containers", must=False)
    print(versions, end="")
    check(versions.count(" ok\n") == 5, "five versions inside the containers")
    check_isolation(stack)
    check_lab()
    second = start_second_backend(stack)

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
    run_sessions(ids)
    check_second_backend(second, ids)
    before = sessions(ids)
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
            stack.compose(
                *("down", "--volumes", "--remove-orphans", "--rmi", "local", "--timeout", "20"),
                must=False,
            )
    seconds = time.monotonic() - began
    if failures:
        print(f"{len(failures)} checks FAILED in {seconds:.0f} s:", *failures, sep="\n  ")
        return 1
    print(f"all checks passed in {seconds:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
