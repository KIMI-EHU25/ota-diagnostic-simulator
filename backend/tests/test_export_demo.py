"""The recorded comparison exporter: allowlist, neutrality, split and reproducibility.

The files in ``frontend/public/recording`` are the committed output of
``scripts/export_demo.py``. These checks read them as a technician page would and hold the
exporter to its observation-only contract: only allowlisted keys and values, no case identity,
no future data before the split, and byte-for-byte repeatability.
"""

from __future__ import annotations

import copy
import importlib.util
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from pydantic import ValidationError

from ota_sim.simulation.scenarios import core_case_label, core_config

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "export_demo.py"
RECORDING = ROOT / "frontend" / "public" / "recording"
PART_NAMES = ("part-1.json", "part-2.json")
CASES = ("actual_stall", "stale_display", "missing_telemetry")
T0_SIM_MS = 40_000
STEP_MS = 5_000
SPLIT_T = 600
END_T = 1055

# Keys that may appear inside engine ``compared_values`` mappings. They are the engine's value
# names, not recording metadata; the set is checked for equality so a new one cannot slip in.
COMPARED_VALUE_KEYS = {
    "age_ms",
    "connected",
    "continuing_progress",
    "displayed_progress_pct",
    "expected_heartbeat_ms",
    "failure_code",
    "gap_pp",
    "last_report_sim_ms",
    "last_reported_stage",
    "retained_bytes",
    "retained_progress_pct",
    "sim_ms",
    "stage",
    "stale_after_ms",
    "terminal_stage",
    "throughput_mbps",
    "unchanged_elapsed_ms",
    "reports_in_window",
    "first_report_sim_ms",
}

# Case names, case labels and private simulator / runner vocabulary. Matching is done by name
# and by value, case-insensitively, over every key and every string in both files.
FORBIDDEN_TOKENS = (
    "actual_stall",
    "stale_display",
    "missing_telemetry",
    "healthy",
    "actual transfer stall",
    "stale progress display",
    "missing telemetry",
    "04 a",
    "05 b",
    "12 c",
    "scenario",
    "case",
    "seed",
    "fault",
    "configuration",
    "config",
    "transfer_freeze",
    "display_freeze",
    "telemetry_suppression",
    "bandwidth_mbps",
    "runner_state",
    "runner",
    "speed",
    "started_at",
    "finished_at",
    "pause_reason",
    "stop_reason",
    "epoch",
    "private",
    "admin",
    "truth",
    "true_stage",
    "true_state",
    "internal",
    "session_id",
    "created_at",
    "recorded_at",
    "event_id",
    "database",
    "localhost",
)


@pytest.fixture(scope="module")
def exporter() -> ModuleType:
    """Load the exporter module; its dataclasses need the module registered for typing."""

    name = "export_demo_under_test"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def committed() -> dict[str, bytes]:
    return {name: (RECORDING / name).read_bytes() for name in PART_NAMES}


@pytest.fixture(scope="module")
def recording(committed: dict[str, bytes]) -> dict[str, dict]:
    return {name: json.loads(data) for name, data in committed.items()}


def _walk_text(node: object):
    """Yield every key and every string value in a JSON tree."""

    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _walk_text(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_text(item)
    elif isinstance(node, str):
        yield node


def _structural_keys(node: object) -> set[str]:
    """Keys outside ``compared_values``; those values are engine vocabulary, checked separately."""

    keys: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            keys.add(key)
            if key not in {"compared_values", "observed_outcome"}:
                keys |= _structural_keys(value)
    elif isinstance(node, list):
        for item in node:
            keys |= _structural_keys(item)
    return keys


def _compared_keys(node: object) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        values = node.get("compared_values")
        if isinstance(values, dict):
            keys |= set(values)
        for value in node.values():
            keys |= _compared_keys(value)
    elif isinstance(node, list):
        for item in node:
            keys |= _compared_keys(item)
    return keys


def _sim_ms_leaves(node: object, path: tuple[object, ...] = ()):
    """Yield (path, value) for every absolute simulation-time field."""

    if isinstance(node, dict):
        for key, value in node.items():
            here = (*path, key)
            if key == "sim_ms" or key.endswith("_sim_ms"):
                if value is not None:
                    assert isinstance(value, int), here
                    yield here, value
            else:
                yield from _sim_ms_leaves(value, here)
    elif isinstance(node, list):
        for position, item in enumerate(node):
            yield from _sim_ms_leaves(item, (*path, position))


def _text_references(part: dict) -> list[int]:
    """Every integer that must index the global text table."""

    references: list[int] = []
    for step in part["steps"]:
        for result in step["results"]:
            references.append(result["summary_detail"])
            references.extend(check["reason"] for check in result["checks"])
            for finding in result["findings"]:
                if finding["status_reason"] is not None:
                    references.append(finding["status_reason"])
    for finding in part["findings"]:
        references.extend(
            [finding["threshold"], finding["suggested_next_check"], finding["uncertainty"]]
        )
    for event in part["events"]:
        references.append(event["evidence"]["threshold"])
    return references


def _all_keys(part: dict) -> set[str]:
    return _structural_keys(part) | _compared_keys(part)


# ------------------------------------------------------------------------ files and allowlist


def test_recording_directory_holds_exactly_the_two_neutral_parts_under_one_megabyte(
    committed: dict[str, bytes],
) -> None:
    names = sorted(path.name for path in RECORDING.iterdir() if path.is_file())
    assert names == list(PART_NAMES)
    for name in names:
        for token in ("stall", "stale", "missing", "healthy", "actual", "telemetry", "case"):
            assert token not in name.lower()
    sizes = {name: len(data) for name, data in committed.items()}
    assert all(size > 0 for size in sizes.values())
    assert sum(sizes.values()) < 1_000_000
    for name, data in committed.items():
        parsed = json.loads(data)
        assert parsed["format"] == "ota-recording/2"
        assert parsed["part"] == (1 if name == "part-1.json" else 2)


def test_both_parts_validate_against_the_strict_allowlist_models(
    exporter: ModuleType, recording: dict[str, dict]
) -> None:
    models = (
        exporter.RecordingPart,
        exporter.VehicleRecord,
        exporter.FindingDefinition,
        exporter.FindingValues,
        exporter.CheckRecord,
        exporter.StepResult,
        exporter.StepRecord,
        exporter.DeliveredReport,
        exporter.EvidenceRecord,
        exporter.EventRecord,
        exporter.ObservedEnd,
    )
    for model in models:
        assert model.model_config["extra"] == "forbid"
        assert model.model_config["frozen"] is True
    for part in recording.values():
        exporter.RecordingPart.model_validate(part)

    declared = set().union(*(set(model.model_fields) for model in models))
    observed: set[str] = set()
    compared: set[str] = set()
    for part in recording.values():
        observed |= _structural_keys(part)
        compared |= _compared_keys(part)
    assert observed == declared
    assert compared == COMPARED_VALUE_KEYS
    # Names only a runner or simulator could know are not part of the allowlist at all.
    for forbidden in (
        "runner_state",
        "speed",
        "started_at",
        "seed",
        "scenario",
        "scenario_id",
        "case",
        "faults",
        "config",
        "true_stage",
        "true_state",
        "session_id",
        "created_at",
    ):
        assert forbidden not in declared


def test_allowlist_models_refuse_an_unlisted_field_at_every_level(
    exporter: ModuleType, recording: dict[str, dict]
) -> None:
    part1, part2 = recording["part-1.json"], recording["part-2.json"]
    finding_step = next(
        step for step in part1["steps"] if any(result["findings"] for result in step["results"])
    )
    step_index = part1["steps"].index(finding_step)
    result_index = next(
        index for index, result in enumerate(finding_step["results"]) if result["findings"]
    )
    targets = [
        ("part", part1, ()),
        ("vehicle", part1, ("vehicles", 0)),
        ("finding definition", part1, ("findings", 0)),
        ("check", part1, ("steps", 0, "results", 0, "checks", 0)),
        ("report", part1, ("reports", 0)),
        ("step", part1, ("steps", 0)),
        ("step result", part1, ("steps", 0, "results", 0)),
        ("step finding", part1, ("steps", step_index, "results", result_index, "findings", 0)),
        ("event", part1, ("events", 0)),
        ("event evidence", part1, ("events", 0, "evidence")),
        ("end", part2, ("end",)),
    ]
    for label, source, path in targets:
        mutated = copy.deepcopy(source)
        node: object = mutated
        for key in path:
            node = node[key]  # type: ignore[index]
        assert isinstance(node, dict), label
        node["seed"] = 42
        with pytest.raises(ValidationError):
            exporter.RecordingPart.model_validate(mutated)


def test_strict_models_refuse_bogus_enum_values_and_non_integer_scalars(
    exporter: ModuleType, recording: dict[str, dict]
) -> None:
    part1 = recording["part-1.json"]
    mutated = copy.deepcopy(part1)
    mutated["steps"][0]["results"][0]["summary"] = "HEALTHY"
    with pytest.raises(ValidationError):
        exporter.RecordingPart.model_validate(mutated)

    mutated = copy.deepcopy(part1)
    mutated["t0_sim_ms"] = "40000"
    with pytest.raises(ValidationError):
        exporter.RecordingPart.model_validate(mutated)

    mutated = copy.deepcopy(part1)
    mutated["steps"][0]["sim_ms"] = float(mutated["steps"][0]["sim_ms"])
    with pytest.raises(ValidationError):
        exporter.RecordingPart.model_validate(mutated)

    mutated = copy.deepcopy(part1)
    mutated["step_ms"] = 1000
    with pytest.raises(ValidationError):
        exporter.RecordingPart.model_validate(mutated)

    mutated = copy.deepcopy(part1)
    mutated["part"] = 3
    with pytest.raises(ValidationError):
        exporter.RecordingPart.model_validate(mutated)


def test_no_case_seed_configuration_fault_or_runner_value_appears_by_name_or_value(
    recording: dict[str, dict], committed: dict[str, bytes]
) -> None:
    raw = b"".join(committed.values()).decode("utf-8").lower()
    for name, part in recording.items():
        haystack = "\n".join(_walk_text(part)).lower()
        for token in FORBIDDEN_TOKENS:
            assert token not in haystack, f"{name} contains {token!r}"
    for token in FORBIDDEN_TOKENS:
        assert token not in raw, f"recording contains {token!r}"

    strings = {value for part in recording.values() for value in _walk_text(part)}
    for case in CASES:
        label = core_case_label(case).lower()
        assert label not in raw
        config = core_config(case)
        assert config.vehicle_id not in raw
        assert config.vehicle_id not in strings
        assert str(config.seed) not in strings
        # Config values that are observed behaviour (the profile, target version) may appear.
        assert config.vehicle_profile in raw
    assert "healthy" not in raw
    assert not any(value == "42" for value in strings)


# --------------------------------------------------------------------------- neutrality


def test_vehicle_codes_filenames_and_order_carry_no_case_identity(
    recording: dict[str, dict],
) -> None:
    part1, part2 = recording["part-1.json"], recording["part-2.json"]
    codes = [vehicle["synthetic_code"] for vehicle in part1["vehicles"]]
    assert codes == ["SYN-VEH-101", "SYN-VEH-102", "SYN-VEH-103"]
    assert [vehicle["synthetic_code"] for vehicle in part2["vehicles"]] == codes
    for code in codes:
        assert code.startswith("SYN-VEH-")
        for token in ("stall", "stale", "missing", "healthy", "download", "telemetry", "progress"):
            assert token not in code.lower()
    used = {report["synthetic_code"] for report in part1["reports"] + part2["reports"]}
    used |= {finding["synthetic_code"] for finding in part1["findings"] + part2["findings"]}
    assert used == set(codes)
    for part in (part1, part2):
        for vehicle in part["vehicles"]:
            assert set(vehicle) == {
                "synthetic_code",
                "profile",
                "starting_version",
                "target_version",
                "package_size_bytes",
            }


def test_changing_seed_vehicle_identifier_configuration_order_or_label_changes_no_byte(
    exporter: ModuleType,
    committed: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = exporter.build_parts()
    assert baseline == committed
    configs = [core_config(case) for case in CASES]

    for seed in (0, 7, 987_654):
        reseeded = [config.model_copy(update={"seed": seed}) for config in configs]
        assert exporter.build_parts(reseeded) == baseline
    for identifier in ("SYN-VEH-999", "SYN-VEH-000"):
        renamed = [config.model_copy(update={"vehicle_id": identifier}) for config in configs]
        assert exporter.build_parts(renamed) == baseline
    combined = [
        config.model_copy(update={"seed": 1234, "vehicle_id": f"SYN-VEH-8{index:02d}"})
        for index, config in enumerate(configs)
    ]
    assert exporter.build_parts(combined) == baseline

    for order in itertools.permutations(range(3)):
        assert exporter.build_parts([configs[index] for index in order]) == baseline

    monkeypatch.setattr(exporter, "CASES", tuple(reversed(CASES)))
    assert exporter.build_parts() == baseline

    monkeypatch.setattr(
        "ota_sim.simulation.scenarios.core_case_label", lambda case: f"renamed case {case}"
    )
    assert exporter.build_parts() == baseline


# ------------------------------------------------------------------ second run and --check


def test_second_generation_and_check_command_are_byte_identical_and_detect_drift(
    exporter: ModuleType,
    committed: dict[str, bytes],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert exporter.build_parts() == exporter.build_parts()

    first, second = tmp_path / "first", tmp_path / "second"
    assert exporter.main(["--directory", str(first)]) == 0
    assert exporter.main(["--directory", str(second)]) == 0
    first_bytes = {path.name: path.read_bytes() for path in sorted(first.iterdir())}
    second_bytes = {path.name: path.read_bytes() for path in sorted(second.iterdir())}
    assert first_bytes == second_bytes == committed
    capsys.readouterr()

    assert exporter.main(["--check", "--directory", str(first)]) == 0
    captured = capsys.readouterr()
    assert "recording matches" in captured.out
    assert captured.err == ""

    (first / "part-1.json").write_bytes(committed["part-1.json"] + b" ")
    assert exporter.main(["--check", "--directory", str(first)]) == 1
    captured = capsys.readouterr()
    assert "part-1.json differs" in captured.err
    assert "recording matches" not in captured.out

    (first / "part-1.json").write_bytes(committed["part-1.json"])
    (first / "extra.json").write_text("{}", encoding="utf-8")
    assert exporter.main(["--check", "--directory", str(first)]) == 1
    assert "unexpected recording file extra.json" in capsys.readouterr().err

    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=dict(os.environ),
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "recording matches" in completed.stdout


# ------------------------------------------------------------------- no future / split data


def test_part_one_contains_no_data_or_hint_of_what_follows_600_seconds(
    recording: dict[str, dict], committed: dict[str, bytes]
) -> None:
    part1, part2 = recording["part-1.json"], recording["part-2.json"]
    split_sim_ms = T0_SIM_MS + SPLIT_T * 1000
    assert part1["part"] == 1
    assert part1["from_t"] == 0 and part1["to_t"] == SPLIT_T
    assert [step["t"] for step in part1["steps"]] == list(range(0, SPLIT_T + 1, 5))
    assert len(part1["steps"]) == 121
    assert len(part1["reports"]) == 323
    assert len(part1["events"]) == 3
    assert len(part1["findings"]) == 3
    assert max(report["delivered_sim_ms"] for report in part1["reports"]) == split_sim_ms
    assert all(report["delivered_sim_ms"] <= split_sim_ms for report in part1["reports"])
    assert all(event["sim_ms"] <= split_sim_ms for event in part1["events"])
    assert all(finding["detected_sim_ms"] <= split_sim_ms for finding in part1["findings"])

    # No absolute simulation time later than the barrier is named anywhere in part 1.
    for path, value in _sim_ms_leaves(part1):
        assert value <= split_sim_ms, path

    # Nothing terminal is visible yet: no terminal report, no closed finding.
    assert all(report["terminal_report"] is False for report in part1["reports"])
    statuses = {
        finding["status"]
        for step in part1["steps"]
        for result in step["results"]
        for finding in result["findings"]
    }
    assert statuses == {"OPEN"}
    assert all(report["reported_stage"] == "DOWNLOADING" for report in part1["reports"])
    assert all(
        finding["resolved_sim_ms"] is None and finding["resolution"] is None
        for step in part1["steps"]
        for result in step["results"]
        for finding in result["findings"]
    )

    # The first part has no end, no outcome and no total-length fields.
    keys = _all_keys(part1)
    for forbidden_key in (
        "end",
        "observed_outcome",
        "next_part",
        "next",
        "part_count",
        "total_parts",
        "total_steps",
        "length",
        "duration",
        "parts",
        "outcome",
    ):
        assert forbidden_key not in keys
    assert "end" not in part1

    raw = committed["part-1.json"].decode("utf-8")
    for token in (
        "UNCONFIRMED",
        "TRANSFER_TIMEOUT",
        "ENDED_UNRESOLVED",
        "RESOLVED",
        "RECOVERED",
        "1055",
        "part-2",
        "part2",
        "observed_outcome",
    ):
        assert token not in raw, token
    # Check results legitimately contain these words; look for an outcome value only.
    assert '"COMPLETED"' not in raw
    for text in part2["texts"]:
        assert text not in raw
    assert "terminal report" not in raw.lower()


def test_part_two_holds_only_later_data_and_the_observed_end(recording: dict[str, dict]) -> None:
    part1, part2 = recording["part-1.json"], recording["part-2.json"]
    split_sim_ms = T0_SIM_MS + SPLIT_T * 1000
    assert part2["part"] == 2
    assert part2["from_t"] == 605 and part2["to_t"] == END_T
    assert [step["t"] for step in part2["steps"]] == list(range(605, END_T + 1, 5))
    assert len(part2["steps"]) == 91

    assert len(part2["reports"]) == 111
    assert all(report["delivered_sim_ms"] > split_sim_ms for report in part2["reports"])
    assert min(report["delivered_sim_ms"] for report in part2["reports"]) == split_sim_ms + STEP_MS
    assert len(part2["events"]) == 2
    assert all(event["sim_ms"] > split_sim_ms for event in part2["events"])
    assert part2["findings"] == []
    for step in part2["steps"]:
        for result in step["results"]:
            for finding in result["findings"]:
                assert 0 <= finding["finding"] < len(part1["findings"])

    # Apart from the shared time origin and the engine's `last_report_sim_ms` reference (the
    # last report before the barrier is what TELEMETRY_STALE compares age against), no absolute
    # simulation time in part 2 is at or before the barrier.
    for path, value in _sim_ms_leaves(part2):
        if path == ("t0_sim_ms",):
            assert value == T0_SIM_MS
        elif path[-1] == "last_report_sim_ms":
            # Also the newest report of a selection, which is never an older one.
            assert value == T0_SIM_MS + 400_000 or value > split_sim_ms
        elif path[-1] == "first_report_sim_ms":
            # A condition that began before the barrier: the baselines at 395 and 480 s.
            assert value in (T0_SIM_MS + 395_000, T0_SIM_MS + 480_000)
        else:
            assert value > split_sim_ms, path

    # The repeated context is identical; only new text is appended for indices after part 1.
    for key in (
        "format",
        "step_ms",
        "t0_sim_ms",
        "engine_version",
        "policy_version",
        "policy_hash",
        "vehicles",
    ):
        assert part2[key] == part1[key]
    assert set(part1["texts"]).isdisjoint(part2["texts"])

    merged_steps = part1["steps"] + part2["steps"]
    assert [step["t"] for step in merged_steps] == list(range(0, END_T + 1, 5))
    assert len(part1["reports"]) + len(part2["reports"]) == 434
    assert len(part1["events"]) + len(part2["events"]) == 5

    end = part2["end"]
    assert end["t"] == END_T
    assert end["sim_ms"] == T0_SIM_MS + END_T * 1000
    assert set(end["observed_outcome"]) == {
        vehicle["synthetic_code"] for vehicle in part1["vehicles"]
    }
    assert set(end["observed_outcome"].values()) == {"COMPLETED", "FAILED", "UNCONFIRMED"}


def test_prose_texts_are_stored_once_and_every_prose_reference_resolves(
    recording: dict[str, dict], committed: dict[str, bytes]
) -> None:
    part1, part2 = recording["part-1.json"], recording["part-2.json"]
    texts = part1["texts"] + part2["texts"]
    assert len(texts) == len(set(texts)) == 40
    assert len(part1["texts"]) == 28
    assert len(part2["texts"]) == 12
    assert set(part1["texts"]).isdisjoint(part2["texts"])
    raw = b"".join(committed.values()).decode("utf-8")
    for text in texts:
        assert raw.count(text) == 1, text

    references = _text_references(part1) + _text_references(part2)
    assert references
    assert all(0 <= index < len(texts) for index in references)
    assert set(references) == set(range(len(texts)))

    # A part 2 index at or above the part 1 table length must point at part 2's own new text.
    part2_new = {index for index in _text_references(part2) if index >= len(part1["texts"])}
    assert part2_new == set(range(len(part1["texts"]), len(texts)))
    assert texts[len(part1["texts"])] == "A fresh terminal report reports FAILED."

    # Prose lives only in the table; the step/finding/event records hold integer indices.
    for step in part1["steps"] + part2["steps"]:
        for result in step["results"]:
            assert isinstance(result["summary_detail"], int)
            for finding in result["findings"]:
                assert finding["status_reason"] is None or isinstance(finding["status_reason"], int)
    for finding in part1["findings"]:
        for field in ("threshold", "suggested_next_check", "uncertainty"):
            assert isinstance(finding[field], int)
