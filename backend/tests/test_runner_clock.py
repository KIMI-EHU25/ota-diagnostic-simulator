"""Unit tests for the injectable runner clock and the rolling achieved-speed meter.

Every test uses an injected fake clock or plain sample times; none waits on real
time and none needs a database.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from ota_sim.runner.clock import Clock, ManualClock, SystemClock
from ota_sim.runner.speed import SpeedMeter

# --------------------------------------------------------------------------- clock


def test_system_clock_delegates_to_monotonic_time_and_asyncio_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(time, "monotonic", lambda: 123.5)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    clock = SystemClock()
    assert clock.monotonic() == 123.5
    asyncio.run(clock.sleep(0.25))
    assert slept == [0.25]


def test_manual_clock_advances_only_when_told() -> None:
    async def scenario() -> None:
        clock = ManualClock(start=5.0)
        sleeper = asyncio.create_task(clock.sleep(2.0))
        await asyncio.sleep(0)
        assert clock.monotonic() == 5.0
        assert clock.pending_sleeps == 1
        assert not sleeper.done()

        clock.advance(1.5)
        await asyncio.sleep(0)
        assert not sleeper.done()

        clock.advance(0.5)
        await asyncio.sleep(0)
        await sleeper
        assert clock.monotonic() == 7.0
        assert clock.sleeps == [2.0]
        assert clock.pending_sleeps == 0

    asyncio.run(scenario())


def test_manual_clock_zero_and_negative_sleeps_yield_without_waiting() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        await clock.sleep(0)
        await clock.sleep(-0.5)
        assert clock.sleeps == [0.0, 0.0]
        assert clock.pending_sleeps == 0
        assert clock.monotonic() == 0.0
        with pytest.raises(ValueError):
            clock.advance(-0.1)

    asyncio.run(scenario())


def test_manual_clock_drops_a_cancelled_sleeper() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        sleeper = asyncio.create_task(clock.sleep(30.0))
        await asyncio.sleep(0)
        assert clock.pending_sleeps == 1
        sleeper.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sleeper
        assert clock.pending_sleeps == 0

    asyncio.run(scenario())


def test_system_and_manual_clocks_satisfy_the_clock_protocol() -> None:
    assert isinstance(SystemClock(), Clock)
    assert isinstance(ManualClock(), Clock)
    assert not isinstance(object(), Clock)


# ------------------------------------------------------------------ achieved speed


def test_achieved_is_unknown_until_a_full_window_has_elapsed() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    assert meter.achieved("session", 0.0) is None
    meter.record("session", 0.0, 0)
    for second in range(1, 10):
        meter.record("session", float(second), second * 1000)
    assert meter.achieved("session", 9.0) is None
    assert meter.achieved("session", 9.999) is None

    meter.record("session", 10.0, 10_000)
    # A sample exactly one window old is enough to anchor the first result.
    assert meter.achieved("session", 10.0) == 1.0
    # A whole window without a sample after the anchor is measured as zero,
    # not unknown: we looked and nothing moved.
    assert meter.achieved("session", 20.0) == 0.0


@pytest.mark.parametrize("speed", [1, 5, 10, 30, 60, 120])
def test_achieved_matches_the_requested_tick_cadence(speed: int) -> None:
    meter = SpeedMeter(window_seconds=10.0)
    meter.record("session", 0.0, 0)
    for tick in range(1, 10 * speed + 1):
        meter.record("session", tick / speed, tick * 1000)
    assert meter.achieved("session", 10.0) == pytest.approx(float(speed), abs=1e-3)


def test_a_slow_phase_lowers_achieved_speed() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    meter.record("session", 0.0, 0)
    for tick in range(1, 301):
        meter.record("session", tick / 30, tick * 1000)
    fast = meter.achieved("session", 10.0)
    assert fast == pytest.approx(30.0, abs=1e-3)

    # From t=10 on only four ticks per second are recorded.
    for tick in range(1, 41):
        meter.record("session", 10.0 + tick / 4, 300_000 + tick * 1000)
    slow = meter.achieved("session", 20.0)
    assert slow == pytest.approx(4.0, abs=1e-3)
    assert fast is not None
    assert slow is not None
    assert slow < fast


def test_achieved_uses_the_last_ten_seconds_not_the_lifetime_average() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    meter.record("session", 0.0, 0)
    for tick in range(1, 301):
        meter.record("session", tick / 30, tick * 1000)
    assert meter.achieved("session", 10.0) == pytest.approx(30.0, abs=1e-3)

    for second in range(1, 6):
        meter.record("session", 10.0 + second, 300_000 + second * 1000)
    # At t=15 the window still holds five fast seconds, so the rate is halfway.
    assert meter.achieved("session", 15.0) == pytest.approx(15.5, abs=1e-3)

    for second in range(6, 11):
        meter.record("session", 10.0 + second, 300_000 + second * 1000)
    # The whole run averaged 15.5, but the last ten seconds ran at 1x.
    assert meter.achieved("session", 20.0) == pytest.approx(1.0, abs=1e-3)


def test_reset_makes_achieved_unknown_and_excludes_old_samples() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    for tick in range(0, 301):
        meter.record("session", tick / 30, tick * 1000)
    assert meter.achieved("session", 10.0) == 30.0

    meter.reset("session")
    assert meter.achieved("session", 10.0) is None
    assert meter.sample_count("session") == 0

    # The session continues at 1x from t=20 after a gap. If old samples still
    # anchored the window, the first sample would report about 20x.
    meter.record("session", 20.0, 500_000)
    assert meter.achieved("session", 20.0) is None
    for second in range(1, 11):
        meter.record("session", 20.0 + second, 500_000 + second * 1000)
    assert meter.achieved("session", 30.0) == 1.0


def test_pause_reset_leaves_the_rate_unknown_for_a_day_and_resume_starts_over() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    for tick in range(0, 301):
        meter.record("session", tick / 30, tick * 1000)
    assert meter.achieved("session", 10.0) == 30.0

    # Pause: reset so no sample from before the pause can count.
    meter.reset("session")
    resumed_at = 10.0 + 86_400.0
    assert meter.achieved("session", resumed_at) is None

    # Resume at 30x; the simulated clock continues where it stopped.
    meter.record("session", resumed_at, 300_000)
    assert meter.achieved("session", resumed_at + 0.5) is None
    for tick in range(1, 301):
        meter.record("session", resumed_at + tick / 30, 300_000 + tick * 1000)
    assert meter.achieved("session", resumed_at + 10.0) == 30.0


def test_a_long_gap_without_new_samples_makes_the_rate_zero() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    for tick in range(0, 301):
        meter.record("session", tick / 30, tick * 1000)
    assert meter.achieved("session", 10.0) == 30.0
    assert meter.achieved("session", 10.0 + 86_400.0) == 0.0


def test_speed_change_reset_discards_the_previous_cadence() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    for second in range(0, 11):
        meter.record("session", float(second), second * 1000)
    assert meter.achieved("session", 10.0) == 1.0

    # Requested speed changes from 1x to 30x: start a new window.
    meter.reset("session")
    meter.record("session", 10.0, 10_000)
    assert meter.achieved("session", 10.0) is None
    for tick in range(1, 301):
        meter.record("session", 10.0 + tick / 30, 10_000 + tick * 1000)
    assert meter.achieved("session", 20.0) == 30.0


def test_duplicate_timestamps_are_safe_and_only_later_samples_count() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    # Samples at one instant cannot produce a finite rate.
    for sim_ms in (0, 1000, 2000):
        meter.record("same", 5.0, sim_ms)
    assert meter.achieved("same", 15.0) == 0.0

    # Duplicate samples at the anchor: the latest sample at that instant anchors.
    meter.record("dup", 0.0, 0)
    meter.record("dup", 0.0, 500)
    meter.record("dup", 10.0, 10_000)
    assert meter.achieved("dup", 10.0) == pytest.approx(0.95, abs=1e-3)
    # Duplicate samples at the latest instant leave the elapsed time unchanged.
    meter.record("dup", 10.0, 10_000)
    assert meter.achieved("dup", 10.0) == pytest.approx(0.95, abs=1e-3)

    meter.record("only", 10.0, 1000)
    assert meter.achieved("only", 20.0) == 0.0


def test_a_decreasing_simulated_clock_is_clamped_to_zero() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    meter.record("session", 0.0, 10_000)
    meter.record("session", 10.0, 5_000)
    assert meter.achieved("session", 10.0) == 0.0


def test_the_meter_prunes_samples_older_than_two_windows() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    for second in range(0, 101):
        meter.record("session", float(second), second * 1000)
    # At t=100 only samples from t=80 through t=100 are retained.
    assert meter.sample_count("session") == 21
    assert meter.achieved("session", 100.0) == 1.0


def test_clear_forgets_every_session_and_sessions_do_not_share_samples() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    for second in range(0, 11):
        meter.record("first", float(second), second * 1000)
    assert meter.achieved("first", 10.0) == 1.0
    assert meter.achieved("second", 10.0) is None

    meter.record("second", 0.0, 0)
    assert meter.achieved("first", 10.0) == 1.0
    meter.reset("never-seen")
    meter.clear()
    assert meter.sample_count("first") == 0
    assert meter.sample_count("second") == 0
    assert meter.achieved("first", 10.0) is None
    assert meter.achieved("second", 10.0) is None


def test_custom_window_uses_its_own_span() -> None:
    meter = SpeedMeter(window_seconds=2.0)
    for second in range(0, 4):
        meter.record("session", float(second), second * 1000)
    assert meter.achieved("session", 1.999) is None
    assert meter.achieved("session", 2.0) == 1.0


@pytest.mark.parametrize("window", [0.0, -1.0])
def test_window_seconds_must_be_positive(window: float) -> None:
    with pytest.raises(ValueError):
        SpeedMeter(window_seconds=window)


def test_a_late_sample_is_ordered_by_its_timestamp() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    meter.record("session", 0.0, 0)
    meter.record("session", 10.0, 10_000)
    meter.record("session", 5.0, 9_000)
    assert meter.achieved("session", 10.0) == 1.0


def test_a_60x_stall_shows_about_half_the_requested_speed_after_five_seconds() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    interval = 1.0 / 60
    for tick in range(0, 601):
        meter.record("session", tick / 60.0, tick * 1000, interval=interval)
    assert meter.achieved("session", 10.0) == pytest.approx(60.0, abs=1e-3)

    # No tick commits for five seconds. The window still spans ten real seconds,
    # but only the fast ticks before the stall plus one expected interval count.
    stalled = meter.achieved("session", 15.0)
    assert stalled is not None
    assert stalled == pytest.approx(30.1, abs=0.1)
    assert 0.0 < stalled < 60.0

    # As time goes on the one-interval credit is used up and the rate keeps
    # falling until a full window has passed without a tick.
    at_nine_point_nine = meter.achieved("session", 19.9)
    assert at_nine_point_nine is not None
    assert at_nine_point_nine == pytest.approx(0.8, abs=0.1)
    assert at_nine_point_nine < stalled

    # A full window without a committed tick is zero, not unknown and not frozen
    # at its last value.
    assert meter.achieved("session", 20.0) == 0.0
    assert meter.achieved("session", 25.0) == 0.0


def test_a_full_window_without_a_tick_reports_zero_not_unknown() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    meter.record("session", 0.0, 0, interval=1.0)
    meter.record("session", 10.0, 10_000, interval=1.0)
    assert meter.achieved("session", 9.999) is None
    assert meter.achieved("session", 10.0) == 1.0
    nearly_nine = meter.achieved("session", 19.999)
    assert nearly_nine is not None and 0.0 < nearly_nine < 1.0
    assert meter.achieved("session", 20.0) == 0.0
    assert meter.achieved("session", 25.0) == 0.0


def test_a_one_x_tick_wait_does_not_flicker_and_an_over_interval_stall_falls() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    for second in range(0, 11):
        meter.record("session", float(second), second * 1000, interval=1.0)
    assert meter.achieved("session", 10.0) == 1.0

    # Waiting for the next 1x tick may not lower the reported rate at any point of
    # the interval: at most that one tick of simulated progress is credited.
    for offset in (0.5, 0.9, 0.999):
        assert meter.achieved("session", 10.0 + offset) == pytest.approx(1.0, abs=1e-3)

    # Past the expected interval the credit is used up: the stall starts to lower it.
    late = meter.achieved("session", 11.5)
    assert late is not None
    assert late < 1.0
    assert late == pytest.approx(10.0 / 10.5, abs=1e-3)
    assert meter.achieved("session", 12.0) == pytest.approx(0.9, abs=1e-3)


def test_no_progress_is_credited_without_an_expected_tick_interval() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    for second in range(0, 11):
        meter.record("session", float(second), second * 1000)
    assert meter.achieved("session", 10.0) == 1.0
    # Without an interval (instant, or a caller that only queries at samples) the
    # latest sample is the end of the measured span.
    assert meter.achieved("session", 10.5) == pytest.approx(10.0 / 10.5, abs=1e-3)

    # ``instant`` is recorded with interval 0: it has no expected next tick, so the
    # time after the latest committed sample is never credited.
    instant = SpeedMeter(window_seconds=10.0)
    for tick in range(0, 21):
        instant.record("instant", 0.5 * tick, tick * 1000, interval=0.0)
    assert instant.achieved("instant", 10.0) == 2.0
    assert instant.achieved("instant", 10.5) == pytest.approx(19.0 / 10.0, abs=1e-3)


def test_the_credited_interval_is_the_one_stored_with_the_latest_sample() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    for second in range(0, 11):
        meter.record("session", float(second), second * 1000, interval=1.0)
    assert meter.achieved("session", 10.5) == pytest.approx(1.0, abs=1e-3)

    # Reset on a speed change: the new 60x samples carry the new cadence, so half a
    # 60x tick later the rate already reflects 60x rather than the old 1x interval.
    meter.reset("session")
    for tick in range(0, 601):
        meter.record("session", 100.0 + tick / 60.0, tick * 1000, interval=1.0 / 60)
    assert meter.achieved("session", 110.0 + 0.5 / 60) == pytest.approx(60.0, abs=1e-3)


def test_an_expected_tick_interval_must_not_be_negative() -> None:
    meter = SpeedMeter(window_seconds=10.0)
    with pytest.raises(ValueError):
        meter.record("session", 0.0, 0, interval=-0.01)
