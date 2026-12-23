"""Documentation, screenshot and launcher checks for the recorded comparison page."""

from __future__ import annotations

import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXACT_REGRESSION_SENTENCE = (
    "Executed 200 deterministic regression sessions across four predefined OTA scenarios, "
    "validating 2,400 expected conditions."
)
FOLLOW_UP_SENTENCE = (
    "Each scenario runs 50 times with identical results; this is a regression test, "
    "not 200 operating conditions and not a concurrency test."
)


def _png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def test_readme_first_screen_has_problem_screenshot_conditions_and_one_command():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    first_screen = text.split("\n## ", 1)[0]

    assert "Three vehicles appear to be stuck at 50%" in first_screen
    assert "docs/images/compare-1440-light.png" in first_screen
    assert (ROOT / "docs" / "images" / "compare-1440-light.png").is_file()
    for condition in ("Transfer stall", "Display behind the download", "Missing telemetry"):
        assert condition in first_screen
    assert "./scripts/demo.sh" in first_screen
    assert "M1" not in text
    assert "M2" not in text
    assert "does not yet include the database" not in text
    assert "manifest-like" not in text
    assert "provenance base fields" not in text
    assert "352 engine tests" not in text
    assert "coverage in CI" not in text


def test_readme_keeps_the_exact_batch_statement_and_its_qualification_together():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert text.count(EXACT_REGRESSION_SENTENCE) == 1
    after = text.split(EXACT_REGRESSION_SENTENCE, 1)[1]
    assert after.lstrip(" \n").startswith(FOLLOW_UP_SENTENCE)
    assert "not 200 operating conditions and not a concurrency test" in after


def test_real_screenshots_exist_at_both_sizes_and_themes():
    expected = {
        "compare-1440-light.png": (1440, 900),
        "compare-1440-dark.png": (1440, 900),
        "compare-390-light.png": (780, 1688),
        "compare-390-dark.png": (780, 1688),
    }
    for name, size in expected.items():
        path = ROOT / "docs" / "images" / name
        assert path.is_file(), name
        assert _png_size(path) == size, name
        assert path.stat().st_size > 20_000, name


def test_demo_launcher_checks_node_and_serves_the_built_page_on_loopback_only():
    path = ROOT / "scripts" / "demo.sh"
    assert path.is_file()
    assert path.stat().st_mode & 0o111
    script = path.read_text(encoding="utf-8")
    for required in (
        "process.versions.node",
        'NODE_MAJOR" != "22"',
        "npm ci",
        "npm run build",
        "SERVE_HOST=127.0.0.1",
        "http://127.0.0.1:",
    ):
        assert required in script, required
    assert "0.0.0.0" not in script


def test_frontend_guide_documents_structure_flow_regeneration_and_live_adapter():
    text = (ROOT / "docs" / "frontend.md").read_text(encoding="utf-8")
    for required in (
        "## Folder architecture",
        "## Data flow",
        "## Adding a live adapter",
        "## Regenerating and checking the recording",
        "ComparisonSource",
        "part-1.json",
        "part-2.json",
        "source/recorded/",
        "eslint.config.mjs",
        "npm run screenshots",
        "scripts/demo.sh",
    ):
        assert required in text, required
    matrix = (ROOT / "docs" / "test-matrix.md").read_text(encoding="utf-8")
    assert "## Supplemental demonstration checks" in matrix
    assert "DEMO-PAGE" in matrix
    assert "not a frozen acceptance ID" in matrix


def test_recorded_export_is_committed_and_under_one_megabyte():
    directory = ROOT / "frontend" / "public" / "recording"
    files = sorted(path.name for path in directory.glob("*.json"))
    assert files == ["part-1.json", "part-2.json"]
    assert sum((directory / name).stat().st_size for name in files) < 1_000_000


def test_frontend_architecture_has_only_the_approved_layers():
    src = ROOT / "frontend" / "src"
    assert sorted(path.name for path in src.iterdir() if path.is_dir()) == [
        "components",
        "contracts",
        "diagnosis",
        "format",
        "pages",
        "playback",
        "source",
    ]


def test_gitignore_ignores_interrupted_coverage_shards():
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".coverage" in ignored
    assert ".coverage.*" in ignored
