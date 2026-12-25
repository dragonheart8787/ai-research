"""Is the wall clock steady enough for the real-clock lease test? Compares wall and monotonic readings; decides run / skip / fail.

THRESHOLD: 100 ms. The test's lease is 2 s and is renewed every 0.2 s, so it takes a jump of about 1.8 s to break it: 100 ms is far below
what could change the outcome, and far above what a healthy clock shows (NTP slews at most 0.5 ms/s, i.e. 3 ms during the probe). Any larger
jump means the clock is being STEPPED, and the size of the next step is unknown.
DURATION: 6 s, one reading every 20 ms, because the jumps reported in M4B-DESIGN-RECORD.md came about every 5 s and lasted about 0.2 s.
Scheduling delays cannot look like jumps: each wall reading is bracketed by two monotonic ones, and only what the bracket cannot explain counts.
The probe says nothing about jumps after it has ended.
"""
from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Literal, NamedTuple

import pytest

from tests.docker_gate import flag

THRESHOLD_MS = 100.0
DURATION_S, PERIOD_S = 6.0, 0.02


class Reading(NamedTuple):
    before: float       # monotonic, s
    wall: float         # wall, s
    after: float        # monotonic, s


class Health(NamedTuple):
    readings: int
    spread_ms: float                            # smallest wall-vs-monotonic drift range that explains all readings
    jumps: tuple[tuple[float, float], ...]      # (seconds into the probe, ms), for steps between neighbouring readings above the threshold

    @property
    def stable(self) -> bool:
        return self.readings >= 2 and self.spread_ms <= THRESHOLD_MS and not self.jumps

    def __str__(self) -> str:
        listed = ", ".join(f"{ms:+.0f} ms at {at:.2f} s" for at, ms in self.jumps[:10]) or "none"
        return (f"{self.readings} readings, wall/monotonic spread {self.spread_ms:.1f} ms (threshold {THRESHOLD_MS:.0f} ms), "
                f"{len(self.jumps)} jump(s): {listed}")


def read() -> Reading:
    before = time.monotonic()
    wall = time.time()
    return Reading(before, wall, time.monotonic())


def sample(duration_s: float = DURATION_S, stop: threading.Event | None = None) -> list[Reading]:
    stop = stop or threading.Event()
    out = [read()]
    while out[-1].after - out[0].before < duration_s and not stop.wait(PERIOD_S):
        out.append(read())
    return out


def assess(readings: Iterable[Reading]) -> Health:
    rs = list(readings)
    # the true offset (wall - monotonic) of each reading lies in [low, high]
    low, high = [r.wall - r.after for r in rs], [r.wall - r.before for r in rs]
    jumps = []
    for i in range(1, len(rs)):
        step = low[i] - high[i - 1] if low[i] > high[i - 1] else min(0.0, high[i] - low[i - 1])
        if abs(step) * 1000 > THRESHOLD_MS:
            jumps.append((rs[i].before - rs[0].before, step * 1000))
    return Health(len(rs), max(0.0, max(low) - min(high)) * 1000 if rs else 0.0, tuple(jumps))


def decide(health: Health, environ: Mapping[str, str]) -> tuple[Literal["run", "skip", "fail"], str]:
    required = flag(environ, "AIROS_REQUIRE_STABLE_CLOCK")
    if health.stable:
        return "run", str(health)
    return ("fail" if required else "skip"), f"the wall clock is unstable: {health}"


def enforce(sampler: Callable[[], list[Reading]] = sample, environ: Mapping[str, str] = os.environ) -> Health:
    health = assess(sampler())
    action, reason = decide(health, environ)
    if action == "fail":
        pytest.fail(f"AIROS_REQUIRE_STABLE_CLOCK=1 but {reason}", pytrace=False)
    if action == "skip":
        pytest.skip(f"SKIPPED: {reason}")
    return health
