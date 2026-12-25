"""Run a batch of synthetic OTA sessions and check every diagnosis against written expectations.

    uv sync --frozen
    uv run --frozen python scripts/run_batch.py --sessions 200 --seed 1000 --output batch-out

Sessions run one after another, each with its own simulator and diagnostic engine. They rotate
through four fixed cases, so this is a regression exercise over four templates. It is not 200
different operating conditions, not a load test and not a measure of accuracy on real vehicles.

Output: sessions.csv (one row per session) and summary.json. The exit code is 0 when every check
of every session holds, 1 when any session fails or raises, and 2 for wrong arguments or an
output path that cannot be created. An existing output path is never overwritten.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import platform
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path

import ota_sim
from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.engine import evaluate
from ota_sim.diagnostics.policy import load_default_policy
from ota_sim.observation.contracts import MAX_SEQUENCE, OtaStage
from ota_sim.simulation.scenarios import CORE_CASES, core_config

DEFAULT_POLICY = load_default_policy()
CHECKPOINT_S = 600
UNKNOWN = "UNKNOWN"
# SimulationConfig.seed uses the same 0..MAX_SEQUENCE bound as a source sequence.
MAX_SEED = MAX_SEQUENCE

# Worked out by hand from the case definitions and the policy, never copied from a run.
# Times are seconds after the first download report. Package: 1,000,000,000 bytes at 10 Mbps,
# which is 1.25 MB/s: 500 MB at t=400 and 750 MB at t=600. The healthy download takes 800 s and
# the stages after it 255 s.
EXPECTED: dict[str, dict[str, object]] = {
    "healthy": {
        "last_reported_bytes": 750_000_000,
        "last_displayed_pct": "75",
        "report_age_s": 0,
        "current_bytes": 750_000_000,
        "current_connected": True,
        "current_throughput_mbps": "10",
        "checkpoint_summary": "NORMAL_OPERATION",
        "checkpoint_assessment": "NORMAL_SUPPORTED",
        "checkpoint_findings": "",
        "observed_outcome": "COMPLETED",
        "last_report_s": 1055,
        "final_summary": "NORMAL_OPERATION",
        "final_assessment": "NORMAL_SUPPORTED",
        "all_events": "",
    },
    "actual_stall": {
        "last_reported_bytes": 500_000_000,
        "last_displayed_pct": "50",
        "report_age_s": 0,
        "current_bytes": 500_000_000,
        "current_connected": True,
        "current_throughput_mbps": "0",
        "checkpoint_summary": "ABNORMAL_OBSERVATION",
        "checkpoint_assessment": "ABNORMAL",
        "checkpoint_findings": "DOWNLOAD_STALLED OPEN@520",
        "observed_outcome": "FAILED",
        "last_report_s": 700,
        "final_summary": "CONFIRMED_FAILURE",
        "final_assessment": "ABNORMAL",
        "all_events": "DOWNLOAD_STALLED OPENED@520; DOWNLOAD_STALLED ENDED_UNRESOLVED@700",
    },
    "stale_display": {
        "last_reported_bytes": 750_000_000,
        "last_displayed_pct": "50",
        "report_age_s": 0,
        "current_bytes": 750_000_000,
        "current_connected": True,
        "current_throughput_mbps": "10",
        "checkpoint_summary": "ABNORMAL_OBSERVATION",
        "checkpoint_assessment": "ABNORMAL",
        "checkpoint_findings": "PROGRESS_REPORTING_MISMATCH OPEN@515",
        "observed_outcome": "COMPLETED",
        "last_report_s": 1055,
        "final_summary": "NORMAL_OPERATION",
        "final_assessment": "NORMAL_SUPPORTED",
        "all_events": (
            "PROGRESS_REPORTING_MISMATCH OPENED@515; PROGRESS_REPORTING_MISMATCH RECOVERED@695"
        ),
    },
    "missing_telemetry": {
        "last_reported_bytes": 500_000_000,
        "last_displayed_pct": "50",
        "report_age_s": 200,
        "current_bytes": UNKNOWN,
        "current_connected": UNKNOWN,
        "current_throughput_mbps": UNKNOWN,
        "checkpoint_summary": "INSUFFICIENT_EVIDENCE",
        "checkpoint_assessment": "UNKNOWN",
        "checkpoint_findings": "TELEMETRY_STALE OPEN@415",
        "observed_outcome": "UNCONFIRMED",
        "last_report_s": 400,
        "final_summary": "INSUFFICIENT_EVIDENCE",
        "final_assessment": "UNKNOWN",
        "all_events": "TELEMETRY_STALE OPENED@415",
    },
}
FIELDS = tuple(EXPECTED["healthy"])
COLUMNS = (
    "session",
    "vehicle_id",
    "seed",
    "case",
    *FIELDS,
    "history_sha256",
    "result",
    "mismatches",
)


def _seconds(sim_ms: int, start_ms: int) -> int | float:
    value = (sim_ms - start_ms) / 1000
    return int(value) if value.is_integer() else value


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def observe(case: str, vehicle_id: str, seed: int) -> dict[str, object]:
    """Run one session and describe what a technician can see at the checkpoint.

    The case name configures the simulator. The diagnostic engine never receives it.
    """

    config = core_config(case).model_copy(update={"vehicle_id": vehicle_id, "seed": seed})
    run = HeadlessRunner(config, policy=DEFAULT_POLICY).run()
    reports = run.observations
    if not reports:
        raise RuntimeError("the session delivered no reports")
    foreign = sorted({report.vehicle_id for report in reports} - {vehicle_id})
    if foreign:
        raise RuntimeError(f"reports carry unexpected vehicle IDs: {', '.join(foreign)}")
    start = next(
        (
            report.source_sim_ms
            for report in reports
            if report.reported_stage is OtaStage.DOWNLOADING
        ),
        None,
    )
    if start is None:
        raise RuntimeError("no delivered DOWNLOADING report anchors the checkpoint")

    # What a technician can know at the checkpoint: nothing delivered later is passed on.
    now = start + CHECKPOINT_S * 1000
    seen = [report for report in reports if report.delivered_sim_ms <= now]
    if not seen:
        raise RuntimeError("no report was delivered by the checkpoint")
    at_checkpoint = evaluate(seen, run.policy, now)
    last = seen[-1]
    stale = any(
        finding.code == "TELEMETRY_STALE" and finding.status.value == "OPEN"
        for finding in at_checkpoint.findings
    )
    live = [event for event in run.emitted_events if event.sim_ms <= now]
    if live != list(at_checkpoint.events):
        raise RuntimeError(
            f"the live run and the checkpoint replay disagree at {now} ms: "
            f"{len(live)} live events vs {len(at_checkpoint.events)} replayed"
        )

    # The vehicle ID differs in every session, so it is left out of the fingerprint.
    history = [report.model_dump(mode="json", exclude={"vehicle_id"}) for report in reports]
    return {
        "last_reported_bytes": last.retained_bytes,
        "last_displayed_pct": _plain(last.displayed_progress_pct),
        "report_age_s": _seconds(now, last.source_sim_ms),
        "current_bytes": UNKNOWN if stale else last.retained_bytes,
        "current_connected": UNKNOWN if stale else last.connected,
        "current_throughput_mbps": UNKNOWN if stale else _plain(last.throughput_mbps),
        "checkpoint_summary": at_checkpoint.summary.value,
        "checkpoint_assessment": at_checkpoint.assessment.value,
        "checkpoint_findings": "; ".join(
            f"{finding.code} {finding.status.value}@{_seconds(finding.detected_sim_ms, start)}"
            for finding in at_checkpoint.findings
        ),
        "observed_outcome": run.observed_outcome,
        "last_report_s": _seconds(reports[-1].source_sim_ms, start),
        "final_summary": run.diagnostics.summary.value,
        "final_assessment": run.diagnostics.assessment.value,
        "all_events": "; ".join(
            f"{event.code} {event.event_type.value.removeprefix('FINDING_')}"
            f"@{_seconds(event.sim_ms, start)}"
            for event in run.diagnostics.events
        ),
        "history_sha256": hashlib.sha256(json.dumps(history, sort_keys=True).encode()).hexdigest(),
    }


def run_session(index: int, seed: int, case: str) -> dict[str, object]:
    row: dict[str, object] = dict.fromkeys(COLUMNS, "")
    vehicle_id = f"SYN-VEH-{index + 1:03d}"
    row.update(session=index + 1, vehicle_id=vehicle_id, seed=seed + index, case=case)
    try:
        row.update(observe(case, vehicle_id, seed + index))
    except Exception as error:  # a broken session stays in the count as a failure
        row.update(result="ERROR", mismatches=f"{type(error).__name__}: {error}")
        return row
    wrong = [
        f"{field}: expected {expected!r}, got {row[field]!r}"
        for field, expected in EXPECTED[case].items()
        if row[field] != expected
    ]
    row.update(result="FAIL" if wrong else "PASS", mismatches=" | ".join(wrong))
    return row


def _git(*args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(Path(ota_sim.__file__).parent), *args],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return done.stdout.strip()


def _prepare_output(parser: argparse.ArgumentParser, path: Path) -> None:
    """Create a fresh output directory; refuse to reuse any existing path."""

    if path.exists() or path.is_symlink():
        parser.error(f"{path} already exists; choose a new directory")
    try:
        path.mkdir(parents=True)
    except OSError as error:
        parser.error(f"cannot create {path}: {error}")


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run and check a batch of synthetic sessions.")
    parser.add_argument("--sessions", type=int, default=200, help="1 to 999 (default 200)")
    parser.add_argument(
        "--seed", type=int, default=1000, help="seed of the first session (default 1000)"
    )
    parser.add_argument(
        "--case-offset",
        type=int,
        default=0,
        help="0 to 3; rotates the four cases across session IDs (default 0)",
    )
    parser.add_argument("--output", type=Path, required=True, help="new directory for the results")
    args = parser.parse_args(argv)
    if not 1 <= args.sessions <= 999:
        parser.error("--sessions must be between 1 and 999")
    if args.seed < 0:
        parser.error("--seed must not be negative")
    if args.seed > MAX_SEED:
        parser.error(f"--seed must be at most {MAX_SEED}")
    if args.seed + args.sessions - 1 > MAX_SEED:
        parser.error(
            f"--seed must be at most {MAX_SEED - args.sessions + 1} for {args.sessions} sessions; "
            f"the last session seed cannot exceed {MAX_SEED}"
        )
    if not 0 <= args.case_offset < len(CORE_CASES):
        parser.error(f"--case-offset must be between 0 and {len(CORE_CASES) - 1}")
    _prepare_output(parser, args.output)
    return args


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    policy_hash = load_default_policy().policy_hash
    began, clock = datetime.now(UTC), time.perf_counter()
    rows = [
        run_session(index, args.seed, CORE_CASES[(index + args.case_offset) % len(CORE_CASES)])
        for index in range(args.sessions)
    ]
    elapsed = time.perf_counter() - clock

    table = args.output / "sessions.csv"
    with table.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

    problems = [
        {"vehicle_id": row["vehicle_id"], "case": row["case"], "mismatches": row["mismatches"]}
        for row in rows
        if row["result"] != "PASS"
    ]
    batch_errors = []
    if len({row["vehicle_id"] for row in rows}) != args.sessions:
        batch_errors.append("vehicle IDs are not unique")
    policy_after = load_default_policy().policy_hash
    if policy_after != policy_hash:
        batch_errors.append(
            f"the policy hash changed during the batch: {policy_hash} -> {policy_after}"
        )
    status = _git("status", "--porcelain", "--untracked-files=no", "--", ".")
    summary = {
        "scope": "Sequential regression over four fixed synthetic cases; not concurrency, not "
        "accuracy on real vehicles.",
        "git_sha": _git("rev-parse", "HEAD"),
        "package_modified": None if status is None else bool(status),
        "arguments": {
            "sessions": args.sessions,
            "seed": args.seed,
            "case_offset": args.case_offset,
        },
        "checkpoint_s": CHECKPOINT_S,
        "policy_hash": policy_hash,
        "sessions": len(rows),
        "results": dict(sorted(Counter(str(row["result"]) for row in rows).items())),
        "sessions_per_case": {
            case: sum(row["case"] == case for row in rows) for case in CORE_CASES
        },
        "passed_per_case": {
            case: sum(row["case"] == case and row["result"] == "PASS" for row in rows)
            for case in CORE_CASES
        },
        "checks_per_session": len(FIELDS),
        "distinct_report_histories": len({row["history_sha256"] for row in rows} - {""}),
        "sessions_with_unknown_current_state": sum(row["current_bytes"] == UNKNOWN for row in rows),
        "problems": problems,
        "batch_errors": batch_errors,
        "sessions_csv_sha256": hashlib.sha256(table.read_bytes()).hexdigest(),
        "volatile": {
            "started_utc": began.isoformat(timespec="seconds"),
            "elapsed_s": round(elapsed, 2),
            "python": platform.python_version(),
            "pydantic": version("pydantic"),
            "platform": f"{platform.system()} {platform.machine()}",
        },
    }
    (args.output / "summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    passed = sum(row["result"] == "PASS" for row in rows)
    print(f"{passed}/{len(rows)} sessions passed all {len(FIELDS)} checks in {elapsed:.1f} s")
    per_case = ", ".join(f"{case} {count}" for case, count in summary["passed_per_case"].items())
    print("passed per case:", per_case)
    print(f"sessions.csv sha256: {summary['sessions_csv_sha256']}")
    for problem in problems[:5]:
        print(f"{problem['vehicle_id']} ({problem['case']}): {problem['mismatches']}")
    if len(problems) > 5:
        print(f"... and {len(problems) - 5} more in {table}")
    for error in batch_errors:
        print(f"batch error: {error}")
    return 1 if problems or batch_errors else 0


if __name__ == "__main__":
    sys.exit(main())
