"""Environment, lockfile and runtime-pin documentation checks for ENV-01/02."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_env_01_and_02_runtime_pins_and_locks_are_committed():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["requires-python"] == ">=3.12,<3.13"
    assert pyproject["project"]["dependencies"] == ["pydantic==2.14.4"]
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


def test_env_01_toolchain_record_names_exact_available_versions_and_missing_dependencies():
    text = (ROOT / "docs" / "toolchain.md").read_text(encoding="utf-8")
    for required in (
        "3.12.13",
        "0.12.3",
        "22.24.0",
        "10.9.9",
        "16.14",
        "1.66.1",
        "npx playwright install chromium",
        "Node.js | 22.x | 24.13.0",
        "Docker Compose | v2 | command not found",
        "**missing required major**",
        "**missing**",
    ):
        assert required in text
    assert "R01" in text
    assert "not used as a substitute" in text


def test_frontend_scaffold_is_typescript_only_and_has_no_runtime_framework_yet():
    sources = list((ROOT / "frontend" / "src").glob("*.ts"))
    assert sources
    text = "\n".join(path.read_text(encoding="utf-8") for path in sources)
    assert "export type" in text
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert "dependencies" not in package
    assert package["scripts"] == {"typecheck": "tsc --noEmit"}
