"""Environment, lockfile and runtime-pin checks for ENV-01/02, and the server log file."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

from ota_sim import server_log
from ota_sim.runner.config import COMMAND_TIMEOUT_SECONDS

ROOT = Path(__file__).resolve().parents[2]


def test_env_01_and_02_runtime_pins_and_locks_are_committed():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["requires-python"] == ">=3.12,<3.13"
    assert pyproject["project"]["dependencies"] == [
        "alembic==1.20.1",
        "asyncpg==0.32.0",
        "fastapi==0.168.4",
        "pydantic==2.14.4",
        "sqlalchemy[asyncio]==2.1.10",
        "uvicorn==0.58.0",
    ]
    assert (ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.12.13"
    assert (ROOT / ".node-version").read_text(encoding="utf-8").strip() == "22.24.0"
    assert (ROOT / "uv.lock").is_file()
    assert (ROOT / "frontend" / "package-lock.json").is_file()

    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert package["engines"] == {"node": ">=22 <23", "npm": "10.9.9"}
    assert package["packageManager"] == "npm@10.9.9"
    assert package["dependencies"] == {"react": "19.3.1", "react-dom": "19.3.1"}
    assert package["devDependencies"] == {
        "@playwright/test": "1.66.1",
        "@types/react": "19.3.4",
        "@types/react-dom": "19.3.0",
        "@vitejs/plugin-react": "6.4.0",
        "eslint": "10.17.0",
        "eslint-plugin-react-hooks": "7.1.1",
        "prettier": "3.10.3",
        "typescript": "5.9.2",
        "typescript-eslint": "8.77.0",
        "vite": "8.4.5",
        "vitest": "5.1.2",
    }
    lock = json.loads((ROOT / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["lockfileVersion"] == 3
    assert lock["packages"][""]["dependencies"] == package["dependencies"]
    assert lock["packages"][""]["devDependencies"] == package["devDependencies"]
    for name, version in {**package["dependencies"], **package["devDependencies"]}.items():
        assert lock["packages"][f"node_modules/{name}"]["version"] == version, name
    assert (ROOT / "frontend" / ".nvmrc").read_text(encoding="utf-8").strip() == "22.24.0"
    npmrc = (ROOT / "frontend" / ".npmrc").read_text(encoding="utf-8").strip()
    assert npmrc == "engine-strict=true"


def test_env_01_toolchain_record_names_exact_observed_versions_and_selection_commands():
    text = (ROOT / "docs" / "toolchain.md").read_text(encoding="utf-8")
    for required in (
        "Python | 3.12.x | 3.12.13",
        "uv | pinned dependency manager | 0.12.3",
        "Node.js | 22.x | 22.24.0",
        "npm | 10.9.9 | 10.9.9",
        "PostgreSQL | 16.x | 16.14",
        "Docker client | — | 29.10.2",
        "Docker server | — | 29.5.2",
        "Docker Compose | v2 | v2.40.3",
        "Colima | — | 0.10.3",
        "Git | available | 2.54.0",
        "24.13.0",
        "11.6.2",
        "1.66.1",
        "161.0.8219.4",
        "npx playwright install chromium",
        'export PATH="$HOME/.local/opt/node-v22.24.0/bin:$PATH"',
        "colima start",
        "colima stop",
        "docker version",
        "docker compose version",
        "npm ci",
        "npm run typecheck",
    ):
        assert required in text
    for stale in (
        "Node.js | 22.x | 24.13.0",
        "Docker Compose | v2 | not installed",
        "not installed",
        "not substituted",
        "does not satisfy",
    ):
        assert stale not in text


def test_frontend_packages_and_versions_match_the_approved_toolchain():
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert package["dependencies"] == {"react": "19.3.1", "react-dom": "19.3.1"}
    assert package["devDependencies"] == {
        "@playwright/test": "1.66.1",
        "@types/react": "19.3.4",
        "@types/react-dom": "19.3.0",
        "@vitejs/plugin-react": "6.4.0",
        "eslint": "10.17.0",
        "eslint-plugin-react-hooks": "7.1.1",
        "prettier": "3.10.3",
        "typescript": "5.9.2",
        "typescript-eslint": "8.77.0",
        "vite": "8.4.5",
        "vitest": "5.1.2",
    }
    for script in (
        "dev",
        "build",
        "preview",
        "lint",
        "format",
        "format:check",
        "typecheck",
        "test",
        "test:e2e",
        "playwright",
        "screenshots",
    ):
        assert package["scripts"][script]
    sources = sorted(path.name for path in (ROOT / "frontend" / "src").glob("*.tsx"))
    assert "main.tsx" in sources
    assert (ROOT / "frontend" / "src" / "pages" / "ComparisonPage.tsx").is_file()


def _release_name(value: str) -> str:
    text = value.strip().removeprefix("v").split(",", 1)[0].strip()
    return text.replace("-beta.", "b")


def test_release_version_is_the_same_everywhere() -> None:
    """pyproject, both locks, the package and the docs name one release."""

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    release = pyproject["project"]["version"]
    assert _release_name(release) == "0.2.0b2"

    uv_lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    project_packages = [
        package for package in uv_lock["package"] if package["name"] == "ota-diagnostic-simulator"
    ]
    assert len(project_packages) == 1
    uv_versions = [project_packages[0]["version"]]

    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    package_lock = json.loads((ROOT / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    frontend_versions = [
        package["version"],
        package_lock["version"],
        package_lock["packages"][""]["version"],
    ]

    architecture = (ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    release_rows = [
        line
        for line in architecture.splitlines()
        if line.startswith("| Release of the repository |")
    ]
    package_rows = [
        line
        for line in architecture.splitlines()
        if line.startswith("| Python distribution, frontend package |")
    ]
    assert len(release_rows) == 1 and len(package_rows) == 1
    architecture_versions = re.findall(r"`([^`]+)`", release_rows[0] + package_rows[0])
    assert len(architecture_versions) == 3, architecture_versions

    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    headings = re.findall(r"^## (.+)$", changelog, flags=re.MULTILINE)
    assert headings, "the changelog has no release heading"
    changelog_versions = [headings[0]]

    names = [release, *uv_versions, *frontend_versions, *architecture_versions, *changelog_versions]
    assert {_release_name(name) for name in names} == {"0.2.0b2"}, names
    assert "unreleased" in headings[0] or re.search(r"\d{4}-\d{2}-\d{2}", headings[0])


# The server log file: five files of 10 MiB, the terminal unchanged, a clear refusal.

LIMIT = 10 * 1024 * 1024
FILES = 5

# Made up; nothing listens there, and the start must end before it matters.
NOWHERE = {
    "OTA_DATABASE_URL": "postgresql+asyncpg://ota_app:made-up-one@127.0.0.1:1/ota",
    "OTA_TECHNICIAN_DATABASE_URL": "postgresql+asyncpg://ota_technician:made-up-two@127.0.0.1:1/ota",
}


@pytest.fixture
def file_logger(tmp_path: Path) -> Iterator[tuple[logging.Logger, Path]]:
    path = tmp_path / "server.log"
    logger = logging.getLogger("test_server_log.file")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    handler = server_log.open_log_file(str(path))
    logger.addHandler(handler)
    yield logger, path
    logger.removeHandler(handler)
    handler.close()
    for left in tmp_path.glob("server.log*"):
        left.unlink()


def test_the_log_keeps_five_files_of_ten_mebibytes_and_the_newest_lines(
    file_logger: tuple[logging.Logger, Path],
) -> None:
    logger, path = file_logger
    # A character outside ASCII needs more bytes than characters; the limit is in bytes.
    padding = "\u4e2d" * 1300
    total = 9_000
    for number in range(total):
        logger.info("line %06d %s", number, padding)
        if number % 500 == 0:
            assert len(list(path.parent.iterdir())) <= FILES
    # Written as \\u4e2d, six bytes each: more than fifty mebibytes went into the log.
    assert total * 1300 * 6 > 60 * 1024 * 1024

    files = [path.with_name(f"server.log.{age}") for age in (4, 3, 2, 1)] + [path]
    assert sorted(path.parent.iterdir()) == sorted(files)
    sizes = [one.stat().st_size for one in files]
    assert max(sizes) <= LIMIT, sizes
    # The older ones are full: the limit is ten, not less.
    assert min(sizes[:-1]) > LIMIT - 10_000, sizes

    kept = [int(n) for one in files for n in re.findall(r" INFO line (\d+) ", one.read_text())]
    assert kept[-1] == total - 1
    assert kept[0] > 0
    assert kept == list(range(kept[0], total)), "a line is missing or out of order"


def test_a_log_file_that_fails_later_is_reported_once_and_disturbs_nothing(
    file_logger: tuple[logging.Logger, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    logger, _ = file_logger
    handler = logger.handlers[0]
    assert isinstance(handler, logging.FileHandler)
    logger.info("one good line")

    class _Full:
        def write(self, _: str) -> None:
            raise OSError(28, "No space left on device")

        def __getattr__(self, name: str) -> object:
            return getattr(stream, name)

    stream, handler.stream = handler.stream, _Full()  # type: ignore[assignment]
    try:
        logger.info("secret-argument %s", 1)
        logger.info("secret-argument %s", 2)
    finally:
        handler.stream = stream
    shown = capsys.readouterr().err
    assert shown == (
        "server log: the log file cannot be written (OSError); every line still appears here\n"
    )
    logger.info("written again")
    assert Path(handler.baseFilename).read_text().endswith(" INFO written again\n")


def _start_server(log_file: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "uvicorn", "ota_sim.api.app:app", "--port", "0"],
        cwd=ROOT,
        env={
            **os.environ,
            **NOWHERE,
            "PYTHONPATH": str(ROOT / "backend"),
            "OTA_LOG_FILE": log_file,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_log_file_that_cannot_be_written_refuses_the_start_with_one_sentence(
    tmp_path: Path,
) -> None:
    closed = tmp_path / "closed"
    closed.mkdir()
    writable_file = closed / "server.log"
    writable_file.touch()
    closed.chmod(0o500)
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    cases = {
        str(tmp_path / "missing-folder" / "server.log"): "No such file or directory",
        str(tmp_path): "it is not an ordinary file",
        str(pipe): "it is not an ordinary file",
    }
    if os.geteuid() != 0:  # nothing is closed to the administrator
        cases[str(closed / "new.log")] = "Permission denied"
        cases[str(writable_file)] = "its folder allows no new files, which the older log files need"
    try:
        for path, reason in cases.items():
            result = _start_server(path)
            assert result.returncode == 1, (path, result.returncode)
            assert result.stdout == ""
            assert result.stderr == f"OTA_LOG_FILE cannot be written: {reason}.\n"
    finally:
        closed.chmod(0o700)


def test_the_lab_waits_clearly_longer_than_a_create_request_can_last() -> None:
    """The lab sends a request again only after the lost one must have ended."""

    source = (ROOT / "frontend" / "src" / "lab" / "make.ts").read_text(encoding="utf-8")
    found = re.findall(r"^export const SETTLE_MS = ([\d_]+);$", source, flags=re.MULTILINE)
    assert len(found) == 1, found
    settle_seconds = int(found[0].replace("_", "")) / 1000
    assert settle_seconds >= 1.5 * COMMAND_TIMEOUT_SECONDS, (
        f"SETTLE_MS is {settle_seconds} s and the limit of the backend {COMMAND_TIMEOUT_SECONDS} s"
    )
