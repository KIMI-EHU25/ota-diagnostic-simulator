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
