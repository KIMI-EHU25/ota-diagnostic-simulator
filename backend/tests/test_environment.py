"""Environment, lockfile and runtime-pin documentation checks for ENV-01/02."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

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
    assert package["devDependencies"] == {"@playwright/test": "1.66.1", "typescript": "5.9.2"}
    lock = json.loads((ROOT / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["lockfileVersion"] == 3
    assert lock["packages"]["node_modules/typescript"]["version"] == "5.9.2"
    assert lock["packages"]["node_modules/@playwright/test"]["version"] == "1.66.1"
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


def test_frontend_scaffold_is_typescript_only_and_has_no_runtime_framework_yet():
    sources = list((ROOT / "frontend" / "src").glob("*.ts"))
    assert sources
    text = "\n".join(path.read_text(encoding="utf-8") for path in sources)
    assert "export type" in text
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert "dependencies" not in package
    assert package["scripts"] == {"typecheck": "tsc --noEmit"}
