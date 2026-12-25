"""The clock-health probe, with fake readings only."""
from __future__ import annotations

import pytest

from tests.clock_health import THRESHOLD_MS, Reading, assess, decide, enforce

REQUIRE = {"AIROS_REQUIRE_STABLE_CLOCK": "1"}
FAIL, SKIP = pytest.fail.Exception, pytest.skip.Exception


def readings(offset_ms=lambda t: 0.0, n=300, bracket_s=0.00001):
    """n readings 20 ms apart; `offset_ms(t)` is the wall clock's error at t seconds."""
    return [Reading(100 + i * 0.02, 1_700_000_000 + i * 0.02 + bracket_s / 2 + offset_ms(i * 0.02) / 1000, 100 + i * 0.02 + bracket_s) for i in range(n)]


def test_a_steady_clock_runs_with_and_without_the_switch():
    h = assess(readings())
    assert h.stable and h.jumps == () and h.spread_ms < 0.01
    for env in ({}, REQUIRE):
        assert decide(h, env)[0] == "run" and enforce(readings, env).stable


@pytest.mark.parametrize("ms", [7900.0, -7900.0, 150.0, -150.0])
def test_a_single_step_either_way_is_unstable_and_reported_with_time_and_size(ms):
    h = assess(readings(lambda t: ms if t >= 3 else 0.0))
    assert not h.stable and len(h.jumps) == 1
    at, size = h.jumps[0]
    assert at == pytest.approx(3.0, abs=0.03) and size == pytest.approx(ms, abs=1)


def test_the_reported_wsl_pattern_a_short_spike_is_caught_as_two_jumps():
    h = assess(readings(lambda t: 7900.0 if 5.0 <= t < 5.2 else 0.0))
    assert not h.stable and [round(ms) for _, ms in h.jumps] == [7900, -7900]


def test_unstable_skips_with_the_jumps_in_the_reason_and_fails_when_required():
    def bad():
        return readings(lambda t: 7900.0 if t >= 3 else 0.0)

    with pytest.raises(SKIP, match=r"unstable.*\+7900 ms at 3\.0"):
        enforce(bad, {})
    with pytest.raises(SKIP):
        enforce(bad, {"AIROS_REQUIRE_STABLE_CLOCK": "0"})
    with pytest.raises(FAIL, match=r"AIROS_REQUIRE_STABLE_CLOCK=1 but .*\+7900 ms at 3\.0"):
        enforce(bad, REQUIRE)
    with pytest.raises(ValueError, match="AIROS_REQUIRE_STABLE_CLOCK"):
        enforce(bad, {"AIROS_REQUIRE_STABLE_CLOCK": "yes"})


def test_the_threshold_boundary():
    assert assess(readings(lambda t: THRESHOLD_MS - 1 if t >= 3 else 0.0)).stable
    assert not assess(readings(lambda t: THRESHOLD_MS + 1 if t >= 3 else 0.0)).stable


def test_a_fast_drift_without_any_step_is_unstable_and_an_ntp_slew_is_not():
    drifting = assess(readings(lambda t: 40.0 * t))              # 4 %: 239 ms over the probe
    assert not drifting.stable and drifting.jumps == () and drifting.spread_ms > THRESHOLD_MS
    assert assess(readings(lambda t: 0.5 * t)).stable


def test_a_scheduling_stall_is_not_mistaken_for_a_jump():
    rs = readings()
    stalled = rs[100]
    rs[100] = Reading(stalled.before, stalled.before + 1_700_000_000 - 100, stalled.before + 0.9)    # descheduled for 0.9 s after reading the wall
    rs[101:] = [Reading(b + 0.9, w + 0.9, a + 0.9) for b, w, a in rs[101:]]
    assert assess(rs).stable


@pytest.mark.parametrize("n", [0, 1])
def test_too_few_readings_prove_nothing(n):
    assert not assess(readings(n=n)).stable
