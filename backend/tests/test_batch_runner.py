"""The batch runner: passing runs, rotation, wrong expectations, errors and argument guards."""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "run_batch.py"
CASES = ("healthy", "actual_stall", "stale_display", "missing_telemetry")
COLUMNS = 21  # session, vehicle_id, seed, case, 14 checks, history_sha256, result, mismatches
EXPECTED_FIELDS = (
    "last_reported_bytes",
    "last_displayed_pct",
    "report_age_s",
    "current_bytes",
    "current_connected",
    "current_throughput_mbps",
    "checkpoint_summary",
    "checkpoint_assessment",
    "checkpoint_findings",
    "observed_outcome",
    "last_report_s",
    "final_summary",
    "final_assessment",
    "all_events",
)


def _load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("batch_runner_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runner() -> ModuleType:
    return _load_runner()


def _read_rows(output: Path) -> list[dict[str, str]]:
    with (output / "sessions.csv").open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _read_summary(output: Path) -> dict[str, object]:
    return json.loads((output / "summary.json").read_text(encoding="utf-8"))


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    backend = str(ROOT / "backend")
    existing_pythonpath = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        f"{backend}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else backend
    )
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


def test_eight_sessions_pass_with_unique_ids_case_rotation_and_same_csv_twice(
    runner: ModuleType, tmp_path: Path
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    arguments = ["--sessions", "8", "--seed", "1000"]

    assert runner.main([*arguments, "--output", str(first)]) == 0
    assert runner.main([*arguments, "--output", str(second)]) == 0

    rows = _read_rows(first)
    assert len(rows) == 8
    assert len(rows[0]) == COLUMNS
    assert [row["vehicle_id"] for row in rows] == [f"SYN-VEH-{index:03d}" for index in range(1, 9)]
    assert [row["session"] for row in rows] == [str(index) for index in range(1, 9)]
    assert [row["seed"] for row in rows] == [str(1000 + index) for index in range(8)]
    assert [row["case"] for row in rows] == [CASES[index % len(CASES)] for index in range(8)]
    assert {row["result"] for row in rows} == {"PASS"}
    assert all(row["mismatches"] == "" for row in rows)
    assert (first / "sessions.csv").read_bytes() == (second / "sessions.csv").read_bytes()

    summary = _read_summary(first)
    assert summary["sessions"] == 8
    assert summary["results"] == {"PASS": 8}
    assert summary["sessions_per_case"] == dict.fromkeys(CASES, 2)
    assert summary["passed_per_case"] == dict.fromkeys(CASES, 2)
    assert summary["checks_per_session"] == len(EXPECTED_FIELDS)
    assert summary["distinct_report_histories"] == 4
    assert summary["problems"] == []
    assert summary["batch_errors"] == []
    assert (
        summary["sessions_csv_sha256"]
        == hashlib.sha256((first / "sessions.csv").read_bytes()).hexdigest()
    )


def test_case_offset_one_moves_every_case_to_another_vehicle_id_and_all_pass(
    runner: ModuleType, tmp_path: Path
) -> None:
    base = tmp_path / "base"
    shifted = tmp_path / "shifted"
    assert runner.main(["--sessions", "4", "--seed", "1000", "--output", str(base)]) == 0
    assert (
        runner.main(
            [
                "--sessions",
                "4",
                "--seed",
                "1000",
                "--case-offset",
                "1",
                "--output",
                str(shifted),
            ]
        )
        == 0
    )

    base_rows = _read_rows(base)
    shifted_rows = _read_rows(shifted)
    assert [row["case"] for row in base_rows] == list(CASES)
    assert [row["case"] for row in shifted_rows] == [
        CASES[(index + 1) % len(CASES)] for index in range(len(CASES))
    ]
    assert {row["result"] for row in shifted_rows} == {"PASS"}
    assert [row["vehicle_id"] for row in shifted_rows] == [row["vehicle_id"] for row in base_rows]
    base_by_case = {row["case"]: row["vehicle_id"] for row in base_rows}
    shifted_by_case = {row["case"]: row["vehicle_id"] for row in shifted_rows}
    assert all(base_by_case[case] != shifted_by_case[case] for case in CASES)

    summary = _read_summary(shifted)
    assert summary["arguments"] == {"sessions": 4, "seed": 1000, "case_offset": 1}
    assert summary["sessions_per_case"] == dict.fromkeys(CASES, 1)
    assert summary["passed_per_case"] == dict.fromkeys(CASES, 1)
    assert summary["problems"] == []


def test_wrong_expectation_exits_one_names_expected_and_actual_and_keeps_session_in_total(
    runner: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setitem(runner.EXPECTED["healthy"], "last_report_s", 9999)
    output = tmp_path / "wrong"

    exit_code = runner.main(["--sessions", "4", "--seed", "1000", "--output", str(output)])

    assert exit_code == 1
    rows = _read_rows(output)
    assert len(rows) == 4
    assert [row["result"] for row in rows] == ["FAIL", "PASS", "PASS", "PASS"]
    assert rows[0]["session"] == "1"
    assert rows[0]["case"] == "healthy"
    assert rows[0]["mismatches"] == "last_report_s: expected 9999, got 1055"
    assert all(row["mismatches"] == "" for row in rows[1:])

    printed = capsys.readouterr()
    assert f"3/4 sessions passed all {len(EXPECTED_FIELDS)} checks" in printed.out
    assert "SYN-VEH-001 (healthy): last_report_s: expected 9999, got 1055" in printed.out

    summary = _read_summary(output)
    assert summary["sessions"] == 4
    assert summary["results"] == {"FAIL": 1, "PASS": 3}
    assert summary["passed_per_case"] == {
        "healthy": 0,
        "actual_stall": 1,
        "stale_display": 1,
        "missing_telemetry": 1,
    }
    assert summary["problems"] == [
        {
            "vehicle_id": "SYN-VEH-001",
            "case": "healthy",
            "mismatches": "last_report_s: expected 9999, got 1055",
        }
    ]


@pytest.mark.parametrize("field", EXPECTED_FIELDS)
def test_wrong_expectation_for_each_expected_field_is_reported(
    field: str,
    runner: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    actual = runner.EXPECTED["healthy"][field]
    wrong = f"wrong-{field}"
    monkeypatch.setitem(runner.EXPECTED["healthy"], field, wrong)
    output = tmp_path / field

    exit_code = runner.main(["--sessions", "1", "--seed", "1000", "--output", str(output)])

    assert exit_code == 1
    rows = _read_rows(output)
    assert len(rows) == 1
    assert rows[0]["result"] == "FAIL"
    message = f"{field}: expected {wrong!r}, got {actual!r}"
    assert rows[0]["mismatches"] == message
    assert message in capsys.readouterr().out
    summary = _read_summary(output)
    assert summary["problems"] == [
        {"vehicle_id": "SYN-VEH-001", "case": "healthy", "mismatches": message}
    ]


def test_session_exception_is_counted_as_error_and_other_sessions_still_run(
    runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = runner.observe
    observed: list[str] = []

    def flaky_observe(case: str, vehicle_id: str, seed: int) -> dict[str, object]:
        observed.append(vehicle_id)
        if vehicle_id == "SYN-VEH-002":
            raise RuntimeError("injected session failure")
        return original(case, vehicle_id, seed)

    monkeypatch.setattr(runner, "observe", flaky_observe)
    output = tmp_path / "errors"

    exit_code = runner.main(["--sessions", "3", "--seed", "1000", "--output", str(output)])

    assert exit_code == 1
    assert observed == ["SYN-VEH-001", "SYN-VEH-002", "SYN-VEH-003"]
    rows = _read_rows(output)
    assert [row["result"] for row in rows] == ["PASS", "ERROR", "PASS"]
    assert rows[1]["vehicle_id"] == "SYN-VEH-002"
    assert rows[1]["case"] == "actual_stall"
    assert rows[1]["mismatches"] == "RuntimeError: injected session failure"
    assert rows[0]["mismatches"] == rows[2]["mismatches"] == ""

    summary = _read_summary(output)
    assert summary["sessions"] == 3
    assert summary["results"] == {"ERROR": 1, "PASS": 2}
    assert summary["passed_per_case"] == {
        "healthy": 1,
        "actual_stall": 0,
        "stale_display": 1,
        "missing_telemetry": 0,
    }
    assert summary["distinct_report_histories"] == 2
    assert summary["problems"] == [
        {
            "vehicle_id": "SYN-VEH-002",
            "case": "actual_stall",
            "mismatches": "RuntimeError: injected session failure",
        }
    ]


def _duplicate_vehicle_ids(runner: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    original = runner.run_session

    def duplicate_session(index: int, seed: int, case: str) -> dict[str, object]:
        row = original(index, seed, case)
        row["vehicle_id"] = "SYN-VEH-001"
        return row

    monkeypatch.setattr(runner, "run_session", duplicate_session)


def test_batch_error_alone_exits_one_when_every_session_passes(
    runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _duplicate_vehicle_ids(runner, monkeypatch)
    hashes = iter(("policy-before", "policy-after"))
    monkeypatch.setattr(
        runner, "load_default_policy", lambda: SimpleNamespace(policy_hash=next(hashes))
    )
    output = tmp_path / "batch-errors"

    # Both batch errors are present; either one alone still leaves the exit code under test.
    exit_code = runner.main(["--sessions", "2", "--seed", "1000", "--output", str(output)])

    assert exit_code == 1
    rows = _read_rows(output)
    assert [row["result"] for row in rows] == ["PASS", "PASS"]
    assert [row["vehicle_id"] for row in rows] == ["SYN-VEH-001", "SYN-VEH-001"]
    summary = _read_summary(output)
    assert summary["problems"] == []
    assert summary["batch_errors"]


def test_policy_hash_change_during_the_batch_is_reported_as_a_batch_error(
    runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashes = iter(("policy-before", "policy-after"))
    monkeypatch.setattr(
        runner, "load_default_policy", lambda: SimpleNamespace(policy_hash=next(hashes))
    )
    output = tmp_path / "policy-changed"

    runner.main(["--sessions", "1", "--seed", "1000", "--output", str(output)])

    rows = _read_rows(output)
    assert [row["result"] for row in rows] == ["PASS"]
    summary = _read_summary(output)
    assert summary["policy_hash"] == "policy-before"
    assert summary["problems"] == []
    assert summary["batch_errors"] == [
        "the policy hash changed during the batch: policy-before -> policy-after"
    ]


def test_duplicate_vehicle_ids_are_reported_as_a_batch_error(
    runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _duplicate_vehicle_ids(runner, monkeypatch)
    output = tmp_path / "duplicate-ids"

    runner.main(["--sessions", "2", "--seed", "1000", "--output", str(output)])

    rows = _read_rows(output)
    assert [row["result"] for row in rows] == ["PASS", "PASS"]
    assert [row["vehicle_id"] for row in rows] == ["SYN-VEH-001", "SYN-VEH-001"]
    summary = _read_summary(output)
    assert summary["problems"] == []
    assert summary["batch_errors"] == ["vehicle IDs are not unique"]


def test_report_with_a_foreign_vehicle_id_fails_its_session(
    runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = runner.HeadlessRunner

    class ForeignVehicleRunner(base):
        def run(self):
            result = super().run()
            reports = list(result.observations)
            reports[-1] = reports[-1].model_copy(update={"vehicle_id": "SYN-VEH-999"})
            return replace(result, observations=tuple(reports))

    monkeypatch.setattr(runner, "HeadlessRunner", ForeignVehicleRunner)
    output = tmp_path / "foreign-id"

    exit_code = runner.main(["--sessions", "1", "--seed", "1000", "--output", str(output)])

    assert exit_code == 1
    rows = _read_rows(output)
    assert [row["result"] for row in rows] == ["ERROR"]
    assert rows[0]["vehicle_id"] == "SYN-VEH-001"
    message = "RuntimeError: reports carry unexpected vehicle IDs: SYN-VEH-999"
    assert rows[0]["mismatches"] == message
    summary = _read_summary(output)
    assert summary["problems"] == [
        {"vehicle_id": "SYN-VEH-001", "case": "healthy", "mismatches": message}
    ]


def test_live_events_must_match_the_checkpoint_replay(
    runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = runner.evaluate

    def replay_without_events(observations, policy, now):
        return original(observations, policy, now).model_copy(update={"events": ()})

    monkeypatch.setattr(runner, "evaluate", replay_without_events)
    output = tmp_path / "replay-mismatch"

    exit_code = runner.main(
        ["--sessions", "1", "--seed", "1000", "--case-offset", "1", "--output", str(output)]
    )

    assert exit_code == 1
    rows = _read_rows(output)
    assert [row["result"] for row in rows] == ["ERROR"]
    assert rows[0]["case"] == "actual_stall"
    message = (
        "RuntimeError: the live run and the checkpoint replay disagree at 640000 ms: "
        "1 live events vs 0 replayed"
    )
    assert rows[0]["mismatches"] == message
    summary = _read_summary(output)
    assert summary["problems"] == [
        {"vehicle_id": "SYN-VEH-001", "case": "actual_stall", "mismatches": message}
    ]


def test_argument_and_output_errors_exit_two_without_creating_or_overwriting_anything(
    tmp_path: Path,
) -> None:
    output = tmp_path / "out"
    rejected = [
        (("--sessions", "0", "--output", str(output)), "--sessions must be between 1 and 999"),
        (
            ("--sessions", "2", "--seed", "-1", "--output", str(output)),
            "--seed must not be negative",
        ),
        (
            ("--sessions", "1", "--seed", "2147483648", "--output", str(output)),
            "--seed must be at most 2147483647",
        ),
        (
            ("--sessions", "2", "--seed", "2147483647", "--output", str(output)),
            "--seed must be at most 2147483646 for 2 sessions",
        ),
        (
            ("--sessions", "1", "--case-offset", "4", "--output", str(output)),
            "--case-offset must be between 0 and 3",
        ),
    ]
    for arguments, message in rejected:
        completed = _run_cli(*arguments)
        assert completed.returncode == 2
        assert message in completed.stderr
        assert not output.exists()

    existing = tmp_path / "existing"
    existing.mkdir()
    sentinel = existing / "sessions.csv"
    sentinel.write_text("keep me\n", encoding="utf-8")
    completed = _run_cli("--sessions", "1", "--seed", "1000", "--output", str(existing))
    assert completed.returncode == 2
    assert "already exists; choose a new directory" in completed.stderr
    assert sentinel.read_text(encoding="utf-8") == "keep me\n"
    assert sorted(path.name for path in existing.iterdir()) == ["sessions.csv"]

    blocker = tmp_path / "blocker"
    blocker.write_text("file, not a directory\n", encoding="utf-8")
    completed = _run_cli("--sessions", "1", "--output", str(blocker / "nested"))
    assert completed.returncode == 2
    assert "cannot create" in completed.stderr
    assert blocker.read_text(encoding="utf-8") == "file, not a directory\n"
    assert not (blocker / "nested").exists()

    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing-target")
    completed = _run_cli("--sessions", "1", "--output", str(dangling))
    assert completed.returncode == 2
    assert "already exists; choose a new directory" in completed.stderr
    assert not (tmp_path / "missing-target").exists()

    dangling_parent = tmp_path / "dangling-parent"
    dangling_parent.symlink_to(tmp_path / "missing-parent")
    completed = _run_cli("--sessions", "1", "--output", str(dangling_parent / "child"))
    assert completed.returncode == 2
    assert "cannot create" in completed.stderr
    assert not (tmp_path / "missing-parent").exists()


def test_the_documents_give_the_numbers_of_the_published_command(tmp_path: Path) -> None:
    """The README and docs/batch-run.md name results of one command; this is that command."""

    output = tmp_path / "out"
    finished = subprocess.run(
        [sys.executable, str(SCRIPT), "--sessions", "200", "--seed", "1000", "--output", output],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    first, *rest = finished.stdout.strip().splitlines()
    page = (ROOT / "docs" / "batch-run.md").read_text(encoding="utf-8")
    shown = page.split("prints:", 1)[1].split("```", 2)[1].strip().splitlines()[1:]
    assert shown == [first.rsplit(" in ", 1)[0] + " in ... s", *rest]
    checks = f"{200 * len(EXPECTED_FIELDS):,}"
    assert f"{len(EXPECTED_FIELDS)} checks\nper session, {checks} in all" in page
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"validating {checks} expected conditions" in readme
