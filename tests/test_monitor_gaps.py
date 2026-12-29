"""The live monitor: what it does when it cannot see, when the pool is empty,
when polls do not arrive on an exact 5-second grid, and when an alert stays true.

No test sleeps or touches the network: sources are scripted and timestamps are given.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import random
from pathlib import Path
from typing import Iterable, Optional

import pytest

from memecheck.common.cex_health import (
    BASIS_BLOWOUT_PCT,
    ELEVATED_FUNDING_PER_8H_PCT,
    EXTREME_FUNDING_PER_8H_PCT,
)
from memecheck.monitor import cex_runner
from memecheck.monitor import runner as runner_mod
from memecheck.monitor import source as source_mod
from memecheck.monitor.action import alert as alert_mod
from memecheck.monitor.action.alert import (
    AlertChannel,
    AlertDispatcher,
    AlertGate,
    DispatchResult,
    NtfyAlertChannel,
    _format_alert,
)
from memecheck.monitor.audit import AuditLogger
from memecheck.monitor.cex_source import CexPerpEvent
from memecheck.monitor.decision import (
    ACTION_ALERT,
    ACTION_EXECUTE,
    ACTION_NONE,
    GAP_ALERT_AFTER,
    KIND_BASELINE_TAKEN,
    KIND_CRITICAL_FLOOR,
    KIND_EMPTY_BASELINE,
    KIND_LARGE_EVENT,
    KIND_POOL_MISSING,
    KIND_SOURCE_GAP,
    KIND_SOURCE_RESUMED,
    RESUME_AFTER,
    DEFAULT_CONFIG,
    Decider,
    Decision,
    GapEpisode,
    decide_baseline_taken,
    decide_gap,
    decide_resumed,
)
from memecheck.monitor.runner import run_monitor, state_for_interval
from memecheck.monitor.source import (
    DexScreenerPollSource,
    LiquidityEvent,
    LiquiditySource,
    SourceGap,
    _event_from_pair,
    _ResolvedPool,
)
from memecheck.monitor.state import MonitorState

# Seconds from the first reading to each of the 28 readings of a real `watch` run at the
# default --interval 5 (audit/base-0xed22ee-7b07-20260602T050222Z.jsonl in this repository).
# A poll is a 5 s sleep plus the request, so they are 5.05 to 5.64 s apart, never 5.00.
REAL_TICK_OFFSETS = [
    0.000, 5.061, 10.127, 15.186, 20.238, 25.295, 30.934,
    35.998, 41.047, 46.103, 51.162, 56.218, 61.559, 66.630,
    71.693, 76.750, 81.808, 86.862, 92.211, 97.264, 102.327,
    107.387, 112.438, 117.487, 122.806, 127.954, 133.002, 138.060,
]

POOL = _ResolvedPool(chain="base", pair_address="0xpool", base_symbol="T", quote_symbol="USDC", dex_id="uniswap")


def reading(ts: float, liq: float, price: float = 1.0, base: float = 100.0, quote: float = 1.0) -> LiquidityEvent:
    return LiquidityEvent(ts=ts, base_reserve=base, quote_reserve=quote, quote_price_usd=100.0,
                          liquidity_usd=liq, price_usd=price, source="test")


class Published072State(MonitorState):
    """The rules as 0.7.2 ran them: every change measured against the OLDEST reading
    inside the window, and against nothing else."""

    def reading_before(self, window_seconds: float) -> Optional[LiquidityEvent]:
        return None


def change_as_0_7_2_computed_it(events: list[LiquidityEvent], window_seconds: float) -> Optional[float]:
    """0.7.2's `windowed_delta_pct`, written out from the published code."""
    if len(events) < 2 or events[-1].ts - events[0].ts < window_seconds:
        return None
    cur = events[-1]
    base = next(e for e in events if e.ts >= cur.ts - window_seconds)
    if base is cur or base.liquidity_usd <= 0:
        return None
    return (cur.liquidity_usd / base.liquidity_usd - 1.0) * 100.0


def decisions(state: MonitorState, tape: Iterable[LiquidityEvent]) -> list[Decision]:
    decider = Decider(DEFAULT_CONFIG)
    out = []
    for ev in tape:
        state.add(ev)
        out.append(decider.decide(state))
    return out


class Scripted(LiquiditySource):
    def __init__(self, items: Iterable[object]) -> None:
        self._items = list(items)

    async def stream(self):
        for item in self._items:
            yield item


class Recording(AlertChannel):
    name = "recording"

    def __init__(self) -> None:
        self.sent: list[tuple[str, Optional[str], str]] = []

    def send_sync(self, decision: Decision, event: LiquidityEvent, header: str) -> DispatchResult:
        self.sent.append((decision.action, decision.kind, _format_alert(decision, event, header)))
        return DispatchResult(channel=self.name, ok=True, detail="recorded")


def audit_records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ----------------------------- real poll timing -----------------------------


def test_the_saved_timings_are_the_ones_in_the_run_log() -> None:
    log = Path(__file__).resolve().parents[1] / "audit" / "base-0xed22ee-7b07-20260602T050222Z.jsonl"
    if not log.exists():
        pytest.skip("the run log is not in this checkout")
    ticks = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if '"kind": "tick"' in line]
    stamps = [t["event"]["ts"] for t in ticks]
    assert [round(s - stamps[0], 3) for s in stamps] == REAL_TICK_OFFSETS


def test_real_polls_are_never_exactly_five_seconds_apart() -> None:
    steps = [b - a for a, b in zip(REAL_TICK_OFFSETS, REAL_TICK_OFFSETS[1:])]
    assert len(REAL_TICK_OFFSETS) == 28
    assert 5.0 < min(steps) and max(steps) < 10.0
    assert all(c - a > 10.0 for a, c in zip(REAL_TICK_OFFSETS, REAL_TICK_OFFSETS[2:]))   # two steps never fit in 10 s


def test_a_one_step_drop_fires_the_ten_second_rule_on_real_timing() -> None:
    """The rule: a 20% drop over 10 s, seen on two ticks in a row. On real timing 0.7.2
    saw a one-step drop on one tick only, at every position in the run; now it fires on
    the tick after the drop appears."""
    for drop_at in range(3, len(REAL_TICK_OFFSETS) - 2):
        tape = [reading(t, 1000.0 if i < drop_at else 700.0) for i, t in enumerate(REAL_TICK_OFFSETS)]
        old = decisions(Published072State(), tape)
        new = decisions(MonitorState(), tape)
        assert [d.action for d in old] == [ACTION_NONE] * len(tape)
        fired = [i for i, d in enumerate(new) if d.action != ACTION_NONE]
        assert fired == [drop_at + 1]
        assert (new[drop_at + 1].action, new[drop_at + 1].kind) == (ACTION_EXECUTE, KIND_LARGE_EVENT)
        assert new[drop_at].metrics["delta_10s_pct"] == pytest.approx(-30.0)
        assert new[drop_at + 2].metrics["delta_10s_pct"] == pytest.approx(0.0)


def test_one_bad_reading_that_recovers_still_does_not_fire() -> None:
    # what the two-tick requirement is for: a single glitched poll
    tape = [reading(t, 700.0 if i == 9 else 1000.0) for i, t in enumerate(REAL_TICK_OFFSETS)]
    assert [d.action for d in decisions(MonitorState(), tape)] == [ACTION_NONE] * len(tape)


def test_on_an_exact_grid_the_new_reference_is_the_old_one() -> None:
    rng = random.Random(11)
    old, new = Published072State(), MonitorState()
    level = 1000.0
    compared = 0
    for i in range(200):
        level *= 1 + rng.uniform(-0.08, 0.08)
        for state in (old, new):
            state.add(reading(5.0 * i, level))
        for window in (10, 60, 300):
            a, b = old.windowed_delta_pct(window), new.windowed_delta_pct(window)
            assert (a is None) == (b is None)
            if a is not None:
                assert b == pytest.approx(a, abs=1e-12)
                compared += 1
    assert compared > 400


def test_a_reading_too_old_to_stand_for_the_window_is_not_used() -> None:
    hourly = MonitorState()
    for i in range(6):
        hourly.add(reading(3600.0 * i, 1000.0 - 100 * i))
    assert [hourly.windowed_delta_pct(w) for w in (10, 60, 300)] == [None, None, None]
    assert hourly.liquidity_vs_baseline_pct() == pytest.approx(-50.0)

    s = MonitorState()
    s.add(reading(0.0, 1000.0))
    s.add(reading(20.0, 800.0))
    assert s.windowed_delta_pct(10) == pytest.approx(-20.0)       # exactly 2 x 10 s old: still used
    assert s.reading_before(10).ts == 0.0
    s.add(reading(40.1, 600.0))
    assert s.windowed_delta_pct(10) is None                       # 20.1 s old: not "10 s ago"
    assert s.windowed_delta_pct(60) is None                       # nothing is 60 s old yet
    assert s.windowed_delta_pct(20) == pytest.approx(-25.0)       # 800 -> 600


def test_the_reference_reading_is_the_newest_one_old_enough() -> None:
    s = MonitorState()
    for ts, liq in ((0.0, 1000.0), (4.0, 900.0), (9.0, 800.0), (15.0, 600.0)):
        s.add(reading(ts, liq))
    assert s.reading_before(10).ts == 4.0                # 9.0 is only 6 s old, 4.0 is 11 s old
    assert s.windowed_delta_pct(10) == pytest.approx((600.0 / 900.0 - 1) * 100)
    empty = MonitorState()
    assert empty.reading_before(10) is None and empty.windowed_delta_pct(10) is None
    empty.add(reading(0.0, 0.0))
    empty.add(reading(10.0, 500.0))
    assert empty.windowed_delta_pct(10) is None          # no percentage of a zero base


# ----------------------------- never later than 0.7.2 -----------------------


class NewReferenceOnly(MonitorState):
    """The window measured against the reading at least W seconds old, and nothing else."""

    def oldest_reading_inside(self, window_seconds: float) -> Optional[LiquidityEvent]:
        return None


def tape_of(points: list[tuple[float, float]]) -> list[LiquidityEvent]:
    return [reading(ts, liq) for ts, liq in points]


def test_the_second_reference_is_the_one_0_7_2_computed() -> None:
    rng = random.Random(5)
    state, events, compared = Published072State(), [], 0
    t, level = 0.0, 1000.0
    for _ in range(400):
        t += 5.0 + rng.uniform(0.05, 0.64) + (rng.choice([0.0, 0.0, 0.0, 17.0, 80.0]) if rng.random() < 0.1 else 0.0)
        level *= 1 + rng.uniform(-0.08, 0.08)
        ev = reading(round(t, 3), level)
        state.add(ev)
        events.append(ev)
        for window in (10, 60, 300):
            expected = change_as_0_7_2_computed_it(events, window)
            assert state.windowed_deltas(window)[0] is None
            got = state.windowed_deltas(window)[1]
            assert (got is None) == (expected is None)
            if got is not None:
                assert got == pytest.approx(expected, abs=1e-12)
                compared += 1
    assert compared > 900


def test_one_reading_that_is_too_high_does_not_set_the_rules_off() -> None:
    """A single bad reading 30% above a level pool. Against the oldest reading inside
    the window the next tick shows a fall of 23%; against the reading ten seconds old
    the tick after it does. Each reference sees it on one tick. Counted together that
    was "two ticks in a row" and an EXECUTE on a pool that had lost nothing."""
    levels = [100_000.0, 100_000.0, 100_000.0, 130_000.0, 100_000.0, 100_000.0, 100_000.0, 100_000.0]
    tape = [reading(5.3 * i, level) for i, level in enumerate(levels)]
    for state in (MonitorState(), Published072State(), NewReferenceOnly()):
        assert [d.action for d in decisions(state, tape)] == [ACTION_NONE] * len(tape)
    # the two changes on the two ticks after the high reading: each reference shows the fall once
    state = MonitorState()
    seen = []
    for ev in tape[:6]:
        state.add(ev)
        seen.append(state.windowed_deltas(10))
    assert seen[4] == (pytest.approx(0.0), pytest.approx(-23.0769, abs=1e-3))
    assert seen[5] == (pytest.approx(-23.0769, abs=1e-3), pytest.approx(0.0))
    # at real poll timing, at any position and for a reading 30%, 50% or 100% too high
    rng = random.Random(3)
    for size in (1.3, 1.5, 2.0):
        for _ in range(60):
            t, tape = 0.0, []
            bad = rng.randrange(4, 36)
            for k in range(40):
                t += 5.0 + rng.uniform(0.05, 0.64)
                tape.append(reading(round(t, 3), 100_000.0 * (1 + rng.uniform(-0.004, 0.004)) * (size if k == bad else 1.0)))
            assert all(d.action == ACTION_NONE for d in decisions(MonitorState(), tape)), (size, bad)
    # a reading that is too LOW for one tick does not fire either
    low = [reading(5.3 * i, 60_000.0 if i == 4 else 100_000.0) for i in range(9)]
    assert all(d.action == ACTION_NONE for d in decisions(MonitorState(), low))


def test_each_reference_keeps_its_own_count() -> None:
    decider = Decider()
    state = MonitorState()
    for ev in (reading(0.0, 1000.0), reading(5.3, 1000.0), reading(10.6, 1000.0), reading(15.9, 700.0)):
        state.add(ev)
        decision = decider.decide(state)
    assert decider._large_event_streak == [1, 1] and decision.action == ACTION_NONE     # the drop, seen by both
    state.add(reading(21.2, 700.0))
    decision = decider.decide(state)
    # the reading at least 10 s old is still the level before the drop; the oldest inside 10 s is after it
    assert decider._large_event_streak == [2, 0]
    assert (decision.action, decision.kind) == (ACTION_EXECUTE, KIND_LARGE_EVENT)
    assert decision.reason == "Large single event: ΔL_10s = -30.0% for 2 consecutive tick(s)"


def test_the_change_over_a_window_is_the_lower_of_the_two_references() -> None:
    s = MonitorState()
    for ts, liq in ((0.0, 1000.0), (4.0, 900.0), (9.0, 1200.0), (15.0, 600.0)):
        s.add(reading(ts, liq))
    # at least 10 s old: the reading at 4.0. The oldest inside the last 10 s: the one at 9.0.
    assert s.reading_before(10).ts == 4.0 and s.oldest_reading_inside(10).ts == 9.0
    assert s.windowed_delta_pct(10) == pytest.approx(-50.0)       # 1200 -> 600, not 900 -> 600
    assert NewReferenceOnly_delta(s, 10) == pytest.approx((600.0 / 900.0 - 1) * 100)
    # the 0.7.2 reference is there only once the buffer spans the window
    young = MonitorState()
    young.add(reading(0.0, 1000.0))
    young.add(reading(6.0, 500.0))
    assert young.oldest_reading_inside(10) is None and young.windowed_delta_pct(10) is None
    young.add(reading(12.0, 400.0))
    assert young.oldest_reading_inside(10).ts == 6.0              # 0.0 is outside the last 10 s
    assert young.windowed_delta_pct(10) == pytest.approx(-60.0)   # 1000 -> 400 (12 s old), lower than 500 -> 400
    alone = MonitorState()
    assert alone.oldest_reading_inside(10) is None
    alone.add(reading(0.0, 1000.0))
    assert alone.oldest_reading_inside(10) is None
    alone.add(reading(3600.0, 900.0))
    assert alone.oldest_reading_inside(10) is None                # only the latest reading is inside the window
    zero = MonitorState()
    for ts, liq in ((0.0, 800.0), (6.0, 0.0), (12.0, 400.0)):
        zero.add(reading(ts, liq))
    assert zero.windowed_delta_pct(10) == pytest.approx(-50.0)    # the zero reading is no base for a percentage


def NewReferenceOnly_delta(state: MonitorState, window: float) -> Optional[float]:
    only = NewReferenceOnly()
    for ev in state._events:
        only.add(ev)
    return only.windowed_delta_pct(window)


def test_a_fall_just_over_the_threshold_is_not_lost_to_a_slightly_low_reading() -> None:
    """Readings from a generated tape at 3-second polling: one step down of 20.3%.
    On the second tick the reading that is at least 10 s old happens to be a slightly
    low one, and against it the fall is 19.8%. 0.7.2 measured against the oldest
    reading inside the window (20.0%) and fired. Both references are used."""
    tape = tape_of([(22.687, 1995023.42), (25.817, 2007207.53), (29.195, 2005336.61), (32.682, 2003808.28),
                    (35.920, 1992472.81), (39.226, 1998592.69), (42.376, 1599734.22), (45.998, 1598296.24)])
    old = decisions(Published072State(), tape)
    new = decisions(MonitorState(), tape)
    one_reference = decisions(NewReferenceOnly(), tape)
    assert [d.action for d in old][-2:] == [ACTION_NONE, ACTION_EXECUTE]
    assert [d.action for d in new][-2:] == [ACTION_NONE, ACTION_EXECUTE] and new[-1].kind == KIND_LARGE_EVENT
    assert one_reference[-1].action == ACTION_NONE
    assert one_reference[-1].metrics["delta_10s_pct"] == pytest.approx(-19.783, abs=0.001)
    assert new[-1].metrics["delta_10s_pct"] == pytest.approx(-20.029, abs=0.001)


def test_a_fall_right_after_a_gap_in_the_readings_is_seen_as_soon_as_it_was() -> None:
    """After a gap, the reading "at least W seconds old" can be too old to use (more
    than 2 W), while the oldest reading inside the window is there."""
    # the 10-second rule: 3-second polling, a 27-second gap, then two steps down
    tape = tape_of([(53.001, 1998439.05), (56.473, 1999343.12), (59.809, 2002988.30), (87.405, 1999015.50),
                    (90.552, 1998935.32), (93.772, 1500941.48), (97.411, 1201567.43), (100.907, 1076852.07)])
    old = [d.action for d in decisions(Published072State(), tape)]
    new = [d.action for d in decisions(MonitorState(), tape)]
    late = [d.action for d in decisions(NewReferenceOnly(), tape)]
    assert old.index(ACTION_EXECUTE) == 6 == new.index(ACTION_EXECUTE)
    assert late.index(ACTION_EXECUTE) == 7                                  # a tick later with one reference
    # the slow-bleed rule: 8-second polling, a 72-second gap, six readings, then half the pool gone
    points = [(8.3 * i, 50_000.0) for i in range(24)]                       # up to t = 190.9
    points += [(265.455 + 8.3 * i, 50_000.0) for i in range(6)] + [(315.241, 25_437.28)]
    tape = tape_of(points)
    old = decisions(Published072State(), tape)
    new = decisions(MonitorState(), tape)
    late = decisions(NewReferenceOnly(), tape)
    assert (old[-1].action, new[-1].action, late[-1].action) == (ACTION_ALERT, ACTION_ALERT, ACTION_NONE)
    assert new[-1].kind == "slow_bleed" and late[-1].metrics["delta_60s_pct"] is None


def random_tape(rng: random.Random) -> list[LiquidityEvent]:
    """A liquidity path at real poll timing: noise, steps down, bleeds, bumps, gaps."""
    interval = rng.choice([3.0, 5.0, 5.0, 8.0])
    exact = rng.random() < 0.15
    kind = rng.choice(["calm", "step", "steps", "bleed", "bump_then_fall", "v", "noisy_bleed", "staircase", "pull"])
    n = rng.choice([40, 80, 120])
    drop_at = rng.randrange(5, n - 5)
    t, level, out = 0.0, 100_000.0, []
    for k in range(n):
        if k:
            t += interval if exact else interval + rng.uniform(0.05, 0.64)
            if not exact and rng.random() < 0.03:
                t += interval * rng.choice([1, 2, 3, 8])                   # failed polls
        if kind == "step" and k == drop_at:
            level *= 1 - rng.choice([0.05, 0.12, 0.2, 0.21, 0.3, 0.45, 0.6])
        elif kind == "steps" and drop_at <= k < drop_at + 3:
            level *= 1 - rng.choice([0.05, 0.1, 0.2, 0.25])
        elif kind == "bleed" and k >= drop_at:
            level *= 1 - rng.choice([0.001, 0.003, 0.006, 0.012])
        elif kind == "noisy_bleed" and k >= drop_at:
            level *= 1 - rng.uniform(-0.01, 0.022)
        elif kind == "bump_then_fall":
            level *= (1 + rng.choice([0.1, 0.3, 0.6])) if k == drop_at else (1 - 0.01 if k > drop_at else 1)
        elif kind == "v" and drop_at <= k < drop_at + 24:
            level *= 0.975 if k < drop_at + 12 else 1.02
        elif kind == "staircase" and k >= drop_at and (k - drop_at) % 11 == 0:
            level *= 1 - rng.choice([0.04, 0.08, 0.11, 0.16])
        elif kind == "pull" and k == drop_at:
            level *= rng.choice([0.05, 0.49, 0.5, 0.51])
        out.append(reading(round(t, 3), level * (1.0 + rng.uniform(-0.004, 0.004))))
    return out


def test_on_no_tick_of_any_tape_do_the_rules_say_less_than_they_did_in_0_7_2() -> None:
    """The same rules, run on the windows as 0.7.2 measured them and as they are
    measured now, over 400 generated tapes. Outside the suite the published 0.7.2
    package itself was run against 6,000 tapes (876,400 ticks) with the same result."""
    severity = {ACTION_NONE: 0, ACTION_ALERT: 1, ACTION_EXECUTE: 2}
    rng = random.Random(20261228)
    ticks = earlier = fired_old = 0
    for _ in range(400):
        tape = random_tape(rng)
        old = [severity[d.action] for d in decisions(Published072State(), tape)]
        new = [severity[d.action] for d in decisions(MonitorState(), tape)]
        assert all(n >= o for o, n in zip(old, new))
        ticks += len(tape)
        if any(old):
            fired_old += 1
            earlier += next(i for i, s in enumerate(new) if s) < next(i for i, s in enumerate(old) if s)
    assert (ticks, fired_old, earlier) == (31_960, 153, 8)          # the comparison had something to compare


# ----------------------------- gaps: what to do about them ------------------


def test_one_or_two_failed_polls_are_noise_and_three_are_an_alert() -> None:
    assert GAP_ALERT_AFTER == 3
    for n in range(1, GAP_ALERT_AFTER):
        d = decide_gap(n, "HTTP 503")
        assert (d.action, d.kind, d.reason) == (ACTION_NONE, None, None)
    d = decide_gap(GAP_ALERT_AFTER, "HTTP 503 for https://x", seconds_since_last_reading=16.4)
    assert (d.action, d.kind) == (ACTION_ALERT, KIND_SOURCE_GAP)     # blind is not EXECUTE: nothing is known
    assert d.reason == ("No reading for 3 polls in a row (last reading 16s ago): "
                        "HTTP 503 for https://x. The pool is NOT being watched.")
    assert d.metrics["stale"] is True and d.metrics["consecutive_failures"] == 3
    assert "(no reading yet)" in decide_gap(5, "x").reason


def test_a_pool_the_source_no_longer_lists_is_reported_as_that() -> None:
    d = decide_gap(4, "empty pair payload", seconds_since_last_reading=21.0, pool_missing=True)
    assert (d.action, d.kind) == (ACTION_ALERT, KIND_POOL_MISSING)
    assert "no longer lists this pool: 4 polls in a row" in d.reason
    assert "drained, delisted or migrated" in d.reason and "NOT being watched" in d.reason
    assert decide_gap(2, "empty pair payload", pool_missing=True).action == ACTION_NONE


# ----------------------------- the source ------------------------------------


def ds_pair(usd: object = 2000.0, **over) -> dict:
    out = {"priceUsd": "0.5", "priceNative": "0.005",
           "liquidity": {"usd": usd, "base": 2000.0, "quote": 10.0}}
    out.update(over)
    return out


def test_an_empty_pool_is_a_reading_of_zero_not_a_failed_poll() -> None:
    # up to 0.7.2 each of these returned None ("could not derive reserves"): no tick, no alert
    for empty in (
        ds_pair(liquidity={"usd": 0, "base": 0, "quote": 0}),
        ds_pair(liquidity={"usd": 0.0, "base": 5e9, "quote": 0}),
        ds_pair(liquidity={"usd": "0", "base": 0, "quote": 0}, priceUsd=None, priceNative=None),
        ds_pair(liquidity={"base": 12.0, "quote": 0}),
    ):
        ev = _event_from_pair(empty, POOL)
        assert ev is not None and ev.liquidity_usd == 0.0 and ev.raw["empty_pool"] is True
        assert (ev.base_reserve, ev.quote_reserve) == (0.0, 0.0)
    assert _event_from_pair(ds_pair(liquidity={"usd": 0, "base": 0, "quote": 0}), POOL).price_usd == 0.5


def test_a_missing_liquidity_block_is_unknown_not_zero() -> None:
    for unknown in (
        {"priceUsd": "0.5", "priceNative": "0.005"},
        ds_pair(liquidity=None),
        ds_pair(liquidity={}),
        ds_pair(liquidity={"usd": None, "base": None, "quote": None}),
    ):
        assert _event_from_pair(unknown, POOL) is None


def test_a_normal_pool_reads_as_before() -> None:
    ev = _event_from_pair(ds_pair(), POOL)
    quote_price = 0.5 / 0.005
    assert ev.liquidity_usd == pytest.approx(2 * 10.0 * quote_price)
    assert (ev.base_reserve, ev.quote_reserve, ev.price_usd) == (2000.0, 10.0, 0.5)
    assert "empty_pool" not in ev.raw


def scripted_source(monkeypatch, answers: list[object]) -> tuple[DexScreenerPollSource, list[str]]:
    primary = {"chainId": "base", "dexId": "uniswap", "pairAddress": "0xpool",
               "baseToken": {"symbol": "T"}, "quoteToken": {"symbol": "USDC"}}
    monkeypatch.setattr(source_mod, "fetch_dex_pairs", lambda a, c=None: (primary, [primary], None))
    served = iter(answers)
    monkeypatch.setattr(source_mod, "get_json", lambda url, timeout=15: next(served))
    errors: list[str] = []
    src = DexScreenerPollSource("0xtoken", interval_seconds=0.0001, on_error=errors.append,
                                enable_migration_resolve=False)
    return src, errors


def take(src: DexScreenerPollSource, n: int) -> list[object]:
    async def run() -> list[object]:
        got: list[object] = []
        async for item in src.stream():
            got.append(item)
            if len(got) == n:
                break
        return got

    return asyncio.run(run())


def test_every_failed_poll_is_in_the_stream_and_the_count_resets(monkeypatch) -> None:
    src, errors = scripted_source(monkeypatch, [
        {"pair": ds_pair()},
        {"_error": "HTTP 503 for https://api.dexscreener.com/x"},
        {"schemaVersion": "1.0.0", "pairs": None, "pair": None},      # a delisted pool, as DexScreener answers
        {"pair": None, "pairs": []},
        {"pair": {"priceUsd": "0.5"}},                                 # no reserves to read
        [1, 2, 3],                                                     # not even an object
        {"pair": ds_pair(usd=1500.0)},
        {"_error": "timed out"},
    ])
    items = take(src, 8)
    kinds = [type(i).__name__ for i in items]
    assert kinds == ["LiquidityEvent", "SourceGap", "SourceGap", "SourceGap", "SourceGap",
                     "SourceGap", "LiquidityEvent", "SourceGap"]
    gaps = [i for i in items if isinstance(i, SourceGap)]
    assert [g.consecutive_failures for g in gaps] == [1, 2, 3, 4, 5, 1]
    assert [g.pool_missing for g in gaps] == [False, True, True, False, False, False]
    assert [g.error for g in gaps] == [
        "HTTP 503 for https://api.dexscreener.com/x", "empty pair payload", "empty pair payload",
        "could not derive reserves", "unexpected answer from DexScreener (not a JSON object)", "timed out",
    ]
    assert all(g.seconds_since_last_reading is not None and g.seconds_since_last_reading >= 0 for g in gaps)
    assert errors == [f"poll error: {g.error}" for g in gaps]


def test_a_source_that_never_answers_reports_gaps_without_a_last_reading(monkeypatch) -> None:
    src, _errors = scripted_source(monkeypatch, [{"_error": "HTTP 500"}] * 3)
    gaps = take(src, 3)
    assert [g.consecutive_failures for g in gaps] == [1, 2, 3]
    assert [g.seconds_since_last_reading for g in gaps] == [None, None, None]


def test_a_drained_pool_comes_through_the_stream_as_zero(monkeypatch) -> None:
    src, errors = scripted_source(monkeypatch, [
        {"pair": ds_pair()},
        {"pair": ds_pair(liquidity={"usd": 0, "base": 0, "quote": 0})},
    ])
    first, second = take(src, 2)
    assert first.liquidity_usd > 0 and isinstance(second, LiquidityEvent) and second.liquidity_usd == 0.0
    assert errors == []


# ----------------------------- the loop --------------------------------------


def gap(ts: float, n: int, missing: bool = False, since: Optional[float] = 5.0) -> SourceGap:
    return SourceGap(ts=ts, consecutive_failures=n, error="HTTP 503",
                     seconds_since_last_reading=since, pool_missing=missing)


def test_blindness_is_logged_every_time_and_alerted_once(tmp_path: Path) -> None:
    channel = Recording()
    audit = AuditLogger(tmp_path / "run.jsonl")
    items = [reading(0.0, 1000.0), reading(5.0, 1000.0)] + [gap(10.0 + 5 * i, i + 1) for i in range(6)]
    stats = asyncio.run(run_monitor(Scripted(items), decider=Decider(), audit=audit,
                                    alerts=AlertDispatcher([channel]), header="T/USDC",
                                    print_each_tick=False))
    audit.close()
    assert (stats.ticks, stats.gaps) == (2, 6)
    assert stats.alerts_fired == 6 - (GAP_ALERT_AFTER - 1)     # failures 3, 4, 5 and 6 are alerts
    assert stats.messages_sent == 1 and len(channel.sent) == 1  # sent once, not four times
    action, kind, text = channel.sent[0]
    assert (action, kind) == (ACTION_ALERT, KIND_SOURCE_GAP)
    assert "No reading for 3 polls in a row" in text and "NOT being watched" in text
    assert "liq=$1.00K" in text and "(last reading)" in text    # the figures are the last ones seen
    records = audit_records(tmp_path / "run.jsonl")
    assert [r["kind"] for r in records] == ["tick", "tick"] + ["gap"] * 2 + ["gap", "dispatch"] + ["gap"] * 3
    logged = [r for r in records if r["kind"] == "gap"]
    assert [r["consecutive_failures"] for r in logged] == [1, 2, 3, 4, 5, 6]
    assert [r["decision"]["action"] for r in logged] == ["NONE", "NONE", "ALERT", "ALERT", "ALERT", "ALERT"]
    assert all(r["after_tick"] == 2 and r["error"] == "HTTP 503" for r in logged)


def test_a_source_that_was_never_readable_alerts_too() -> None:
    channel = Recording()
    stats = asyncio.run(run_monitor(Scripted([gap(5.0 * i, i + 1, since=None) for i in range(4)]),
                                    alerts=AlertDispatcher([channel]), print_each_tick=False))
    assert (stats.ticks, stats.gaps, stats.messages_sent) == (0, 4, 1)
    text = channel.sent[0][2]
    assert "(no reading yet)" in text and stats.last_event is None
    assert "liq=" not in text and "px=" not in text and text.splitlines()[-1] == "no reading yet"


def test_a_pool_that_drops_out_of_the_source_alerts_as_missing() -> None:
    channel = Recording()
    items = [reading(0.0, 1000.0)] + [gap(5.0 + 5 * i, i + 1, missing=True) for i in range(3)]
    asyncio.run(run_monitor(Scripted(items), alerts=AlertDispatcher([channel]), print_each_tick=False))
    assert [(a, k) for a, k, _ in channel.sent] == [(ACTION_ALERT, KIND_POOL_MISSING)]


def test_readings_after_a_gap_carry_on_from_the_same_baseline() -> None:
    items = [reading(0.0, 1000.0), gap(5.0, 1), gap(10.0, 2), reading(15.0, 400.0)]
    stats = asyncio.run(run_monitor(Scripted(items), decider=Decider(), print_each_tick=False))
    assert (stats.ticks, stats.gaps) == (2, 2)
    assert (stats.last_decision.action, stats.last_decision.kind) == (ACTION_EXECUTE, KIND_CRITICAL_FLOOR)
    assert stats.last_decision.metrics["delta_vs_baseline_pct"] == pytest.approx(-60.0)


def test_a_drained_pool_is_an_execute() -> None:
    channel = Recording()
    drained = LiquidityEvent(ts=10.0, base_reserve=0.0, quote_reserve=0.0, quote_price_usd=0.0,
                             liquidity_usd=0.0, price_usd=0.5, source="test")
    items = [reading(0.0, 1000.0), reading(5.0, 1000.0), drained]
    stats = asyncio.run(run_monitor(Scripted(items), decider=Decider(),
                                    alerts=AlertDispatcher([channel]), print_each_tick=False))
    assert stats.executes_fired == 1 and stats.last_decision.kind == KIND_CRITICAL_FLOOR
    assert stats.last_decision.reason == "Liquidity at 0% of L0 (critical floor 50%)"
    assert stats.last_decision.metrics["invariant_vs_baseline_pct"] == pytest.approx(-100.0)
    assert [(a, k) for a, k, _ in channel.sent] == [(ACTION_EXECUTE, KIND_CRITICAL_FLOOR)]


def test_max_ticks_counts_polls_so_a_run_ends_even_if_nothing_ever_answers() -> None:
    items = [gap(0.0, 1, since=None), reading(5.0, 1000.0), gap(10.0, 1), reading(15.0, 1000.0), reading(20.0, 1000.0)]
    stats = asyncio.run(run_monitor(Scripted(items), max_ticks=3, print_each_tick=False))
    assert (stats.ticks, stats.gaps) == (1, 2) and stats.last_event.ts == 5.0

    class NeverAnswers(LiquiditySource):
        async def stream(self):
            n = 0
            while True:                     # up to 0.8.0's first draft this ran for ever under --max-ticks
                n += 1
                yield gap(5.0 * n, n, since=None)

    dead = asyncio.run(run_monitor(NeverAnswers(), max_ticks=7, print_each_tick=False))
    assert (dead.ticks, dead.gaps) == (0, 7)
    cex_dead = asyncio.run(cex_runner.run_cex_monitor(NeverAnswers(), max_ticks=4, print_each_tick=False))
    assert (cex_dead.ticks, cex_dead.gaps) == (0, 4)


# ----------------------------- an alert that stays true ---------------------


def test_the_gate_sends_new_and_different_alerts_at_once_and_repeats_slowly() -> None:
    gate = AlertGate(repeat_seconds=300.0)
    floor = Decision(ACTION_EXECUTE, "r", {}, KIND_CRITICAL_FLOOR)
    bleed = Decision(ACTION_ALERT, "r", {}, "slow_bleed")
    escalated = Decision(ACTION_EXECUTE, "r", {}, "slow_bleed")
    quiet = Decision(ACTION_NONE)
    assert gate.should_send(quiet, 0.0) is False
    assert gate.should_send(bleed, 0.0) is True                  # new
    assert gate.should_send(bleed, 5.0) is False                 # the same one, still true
    assert gate.should_send(escalated, 10.0) is True             # same rule, more severe
    assert gate.should_send(floor, 15.0) is True                 # a different rule
    assert gate.should_send(floor, 314.9) is False               # 299.9 s after it went out
    assert gate.should_send(floor, 315.0) is True                # 300 s: repeated
    assert gate.held_back(floor) == 1 and gate.held_back(floor) == 0


def test_an_alert_that_went_away_and_comes_back_is_a_new_alert() -> None:
    gate = AlertGate(repeat_seconds=300.0)          # forgets an alert after 3 decisions without it
    drop = Decision(ACTION_EXECUTE, "r", {}, KIND_LARGE_EVENT)
    quiet = Decision(ACTION_NONE)
    assert gate.should_send(drop, 0.0) is True
    for i in range(1, 4):
        assert gate.should_send(quiet, 5.0 * i) is False
    assert gate.should_send(drop, 20.0) is True      # a second drop 20 s later is a second event
    # one or two quiet ticks are a flicker, not an ending: still the same standing alert
    assert gate.should_send(quiet, 25.0) is False
    assert gate.should_send(quiet, 30.0) is False
    assert gate.should_send(drop, 35.0) is False
    assert gate.should_send(quiet, 40.0) is False
    assert gate.should_send(drop, 45.0) is False
    assert gate.held_back(drop) == 2
    # another alert in between counts as "without it" for the first
    other = Decision(ACTION_ALERT, "r", {}, "slow_bleed")
    gate2 = AlertGate(repeat_seconds=300.0, clear_after=2)
    assert gate2.should_send(drop, 0.0) is True
    assert gate2.should_send(other, 5.0) is True
    assert gate2.should_send(other, 10.0) is False
    assert gate2.should_send(drop, 15.0) is True     # forgotten after two decisions that were not it


def test_a_repeat_of_zero_sends_everything() -> None:
    gate = AlertGate(repeat_seconds=0)
    floor = Decision(ACTION_EXECUTE, "r", {}, KIND_CRITICAL_FLOOR)
    assert [gate.should_send(floor, float(t)) for t in range(5)] == [True] * 5
    assert gate.held_back(floor) == 0


def under_the_floor_tape() -> list[LiquidityEvent]:
    # 150 readings 5 s apart; from the 11th on, the pool sits at 40% of where it started
    return [reading(5.0 * i, 1000.0 if i < 10 else 400.0) for i in range(150)]


def test_a_pool_under_its_floor_is_one_message_per_repeat_not_one_per_tick(tmp_path: Path) -> None:
    channel = Recording()
    audit = AuditLogger(tmp_path / "run.jsonl")
    stats = asyncio.run(run_monitor(Scripted(under_the_floor_tape()), decider=Decider(), audit=audit,
                                    alerts=AlertDispatcher([channel]), print_each_tick=False))
    audit.close()
    assert stats.executes_fired == 140                          # every tick from the 11th is an EXECUTE decision
    # the floor is crossed at t=50 s (tick 11); 300 s later is t=350 (tick 71), then t=650 (tick 131)
    sent = [r for r in audit_records(tmp_path / "run.jsonl") if r["kind"] == "dispatch"]
    assert [r["tick"] for r in sent] == [11, 71, 131]
    assert [r["not_sent_since_last"] for r in sent] == [0, 59, 59]
    assert {r["rule"] for r in sent} == {KIND_CRITICAL_FLOOR}
    assert stats.messages_sent == 3 == len(channel.sent)
    assert all(r["kind"] == "dispatch" or r["decision"]["kind"] in (None, KIND_CRITICAL_FLOOR)
               for r in audit_records(tmp_path / "run.jsonl"))


def test_with_no_repeat_window_it_is_every_tick_as_it_used_to_be() -> None:
    channel = Recording()
    stats = asyncio.run(run_monitor(Scripted(under_the_floor_tape()), decider=Decider(),
                                    alerts=AlertDispatcher([channel]), print_each_tick=False,
                                    alert_repeat_seconds=0))
    assert stats.messages_sent == 140 == len(channel.sent)


def test_without_alert_channels_nothing_is_sent_and_the_counts_still_hold() -> None:
    stats = asyncio.run(run_monitor(Scripted(under_the_floor_tape()), decider=Decider(), print_each_tick=False))
    assert (stats.executes_fired, stats.messages_sent) == (140, 0)


# ----------------------------- why the depth moved --------------------------


def test_the_metrics_tell_a_withdrawal_from_a_sell_off() -> None:
    # Constant product: base x quote = k. Selling moves along the curve (k unchanged, price down).
    start = reading(0.0, 2000.0, price=1.0, base=1000.0, quote=1000.0)
    # a 75% sell-off: price x 0.25 -> quote x 0.5, base x 2, k unchanged; quote-side depth halves
    sold = reading(5.0, 1000.0, price=0.25, base=2000.0, quote=500.0)
    # half the liquidity withdrawn at an unchanged price: both sides halve
    pulled = reading(5.0, 1000.0, price=1.0, base=500.0, quote=500.0)
    for later, invariant, price in ((sold, 0.0, -75.0), (pulled, -50.0, 0.0)):
        state = MonitorState()
        state.add(start)
        state.add(later)
        m = Decider().decide(state).metrics
        assert m["delta_vs_baseline_pct"] == pytest.approx(-50.0)      # the same fall in depth
        assert m["invariant_vs_baseline_pct"] == pytest.approx(invariant)
        assert m["price_vs_baseline_pct"] == pytest.approx(price)


def test_the_alert_text_carries_both_numbers_when_reserves_are_known() -> None:
    state = MonitorState()
    state.add(reading(0.0, 2000.0, price=1.0, base=1000.0, quote=1000.0))
    state.add(reading(5.0, 800.0, price=0.16, base=2500.0, quote=400.0))
    d = Decider().decide(state)
    assert d.action == ACTION_EXECUTE
    text = _format_alert(d, state.current, "T/USDC")
    assert "since start: pool invariant +0.0%  price -84.0%" in text
    # a tape has no reserves: the line is left out instead of saying +0.0%
    tape_state = MonitorState()
    for ev in (LiquidityEvent(0.0, 0.0, 0.0, 1.0, 2000.0, 1.0, "tape"), LiquidityEvent(5.0, 0.0, 0.0, 1.0, 800.0, 1.0, "tape")):
        tape_state.add(ev)
    tape_decision = Decider().decide(tape_state)
    assert tape_decision.metrics["invariant_vs_baseline_pct"] is None
    assert "pool invariant" not in _format_alert(tape_decision, tape_state.current, "T")


# ----------------------------- the watch command ----------------------------


class OneReading(LiquiditySource):
    pool = POOL

    def __init__(self, *args, **kwargs) -> None:
        self.kwargs = kwargs

    async def stream(self):
        yield reading(0.0, 1000.0)


@pytest.mark.parametrize("interval, warned", [(5.0, False), (8.9, False), (9.0, True), (10.0, True), (30.0, True)])
def test_watch_says_when_the_ten_second_rule_cannot_fire(monkeypatch, capsys, interval, warned) -> None:
    for name in ("MEMECHECK_TELEGRAM_TOKEN", "MEMECHECK_DISCORD_WEBHOOK", "MEMECHECK_NTFY_TOPIC"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runner_mod, "DexScreenerPollSource", OneReading)
    code = runner_mod.run_watch_cli("0xtoken", forced_chain=None, interval=interval, max_ticks=1,
                                    audit_enabled=False)
    err = capsys.readouterr().err
    assert code == 0
    assert ("the 10-second rule may not fire" in err) is warned      # a poll is its interval plus the request
    assert "stopped after 1 tick(s) and 0 failed poll(s)" in err


def test_watch_on_a_token_with_no_pool_exits_3(monkeypatch, capsys) -> None:
    def no_pool(*args, **kwargs):
        raise RuntimeError("Cannot resolve pool for 0xtoken: no pair")

    monkeypatch.setattr(runner_mod, "DexScreenerPollSource", no_pool)
    assert runner_mod.run_watch_cli("0xtoken", forced_chain=None, interval=5.0, max_ticks=1) == 3
    assert "watch: Cannot resolve pool" in capsys.readouterr().err


def test_the_watch_log_records_start_gaps_and_stop(monkeypatch, tmp_path: Path, capsys) -> None:
    class Flaky(OneReading):
        async def stream(self):
            yield reading(0.0, 1000.0)
            for i in range(3):
                yield gap(5.0 + 5 * i, i + 1)
            for i in range(3):
                yield reading(20.0 + 5 * i, 1000.0)

    for name in ("MEMECHECK_TELEGRAM_TOKEN", "MEMECHECK_DISCORD_WEBHOOK", "MEMECHECK_NTFY_TOPIC"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runner_mod, "DexScreenerPollSource", Flaky)
    code = runner_mod.run_watch_cli("0xtoken", forced_chain=None, interval=5.0, max_ticks=7,
                                    audit_dir=tmp_path, alert_repeat_seconds=120.0)
    captured = capsys.readouterr()
    assert code == 0
    (log,) = list(tmp_path.iterdir())
    records = audit_records(log)
    # the all-clear goes out on the third reading in a row, just before that reading is logged
    assert [r["kind"] for r in records] == ["start", "tick", "gap", "gap", "gap", "dispatch",
                                            "tick", "tick", "dispatch", "tick", "stop"]
    assert [r["rule"] for r in records if r["kind"] == "dispatch"] == [KIND_SOURCE_GAP, KIND_SOURCE_RESUMED]
    assert records[0]["alert_repeat_seconds"] == 120.0 and records[0]["interval_seconds"] == 5.0
    assert records[-1] == {**records[-1], "ticks": 4, "gaps": 3, "messages_sent": 2, "retries": 0}
    assert "NOT being watched" in captured.err                    # the console channel
    assert "[RESUMED] " in captured.err
    assert "Readings resumed after 3 failed polls in a row (5s without a reading)." in captured.err
    assert "1 alert tick(s), 0 execute tick(s), 2 message(s) sent" in captured.err
    assert captured.out.count("✓") == 1 and captured.out.count("⚠ ALERT") == 1


# ----------------------------- the exchange-side monitor --------------------


def perp(ts: float, funding: Optional[float] = 0.0, basis: Optional[float] = 0.0, oi: Optional[float] = 1_000_000.0) -> CexPerpEvent:
    return CexPerpEvent(ts=ts, symbol="XRP", mark=1.0, index=1.0, funding_per_8h_pct=funding,
                        funding_next_pct=None, basis_pct=basis, vol_24h_usd=5e6,
                        open_interest_usd=oi, spread_bps=1.0, change_24h_pct=0.0)


def cex_decision(events: list[CexPerpEvent], side: Optional[str] = None) -> Decision:
    state = cex_runner.CexState()
    for ev in events:
        state.add(ev)
    return cex_runner._decide_cex(state, side=side)


def test_cex_rules_fire_at_their_thresholds_and_not_below() -> None:
    quiet = cex_decision([perp(0.0)])
    assert (quiet.action, quiet.kind) == (ACTION_NONE, None)
    assert cex_decision([perp(0.0, funding=EXTREME_FUNDING_PER_8H_PCT * 0.99)]).action == ACTION_NONE
    for sign in (1, -1):
        d = cex_decision([perp(0.0, funding=sign * EXTREME_FUNDING_PER_8H_PCT)])
        assert (d.action, d.kind) == (ACTION_ALERT, "funding_extreme")
        assert "a year, not compounded" in d.reason and "APY" not in d.reason
    assert cex_decision([perp(0.0, basis=BASIS_BLOWOUT_PCT * 0.99)]).action == ACTION_NONE
    assert cex_decision([perp(0.0, basis=BASIS_BLOWOUT_PCT)]).kind == "basis_premium"
    assert cex_decision([perp(0.0, basis=-BASIS_BLOWOUT_PCT)]).kind == "basis_discount"
    limit = cex_runner.OI_DROP_FLAG_PCT
    just_inside = [perp(0.0), perp(30.0, oi=1_000_000.0 * (1 - (limit - 0.1) / 100))]
    assert cex_decision(just_inside).action == ACTION_NONE
    dropped = cex_decision([perp(0.0), perp(30.0, oi=1_000_000.0 * (1 - (limit + 0.1) / 100))])
    assert dropped.kind == "oi_drop" and dropped.metrics["oi_delta_pct"] == pytest.approx(-(limit + 0.1))


def test_cex_funding_against_the_side_needs_a_side_and_the_right_sign() -> None:
    assert ELEVATED_FUNDING_PER_8H_PCT < EXTREME_FUNDING_PER_8H_PCT
    elevated = ELEVATED_FUNDING_PER_8H_PCT
    assert cex_decision([perp(0.0, funding=elevated)]).action == ACTION_NONE               # no side given
    assert cex_decision([perp(0.0, funding=elevated)], side="long").kind == "funding_against_side"
    assert cex_decision([perp(0.0, funding=elevated)], side="short").action == ACTION_NONE  # shorts are paid
    assert cex_decision([perp(0.0, funding=-elevated)], side="short").kind == "funding_against_side"
    assert cex_decision([perp(0.0, funding=-elevated)], side="long").action == ACTION_NONE
    both = cex_decision([perp(0.0, funding=EXTREME_FUNDING_PER_8H_PCT, basis=BASIS_BLOWOUT_PCT)], side="long")
    assert both.kind == "funding_extreme+funding_against_side+basis_premium"
    assert cex_decision([perp(0.0, funding=None, basis=None, oi=None)]).action == ACTION_NONE


def test_cex_funding_that_stays_extreme_is_one_message_per_repeat(tmp_path: Path) -> None:
    channel = Recording()
    audit = AuditLogger(tmp_path / "cex.jsonl")
    events = [perp(30.0 * i, funding=EXTREME_FUNDING_PER_8H_PCT * 2) for i in range(30)]   # 15 minutes
    stats = asyncio.run(cex_runner.run_cex_monitor(Scripted(events), alerts=AlertDispatcher([channel]),
                                                   audit=audit, header="XRP perp", print_each_tick=False))
    audit.close()
    assert (stats.ticks, stats.alerts_fired) == (30, 30)
    sent = [r for r in audit_records(tmp_path / "cex.jsonl") if r["kind"] == "dispatch"]
    assert [r["tick"] for r in sent] == [1, 11, 21]              # t = 0, 300 and 600 s
    assert stats.messages_sent == 3 == len(channel.sent)
    every = asyncio.run(cex_runner.run_cex_monitor(Scripted(events), alerts=AlertDispatcher([Recording()]),
                                                   print_each_tick=False, alert_repeat_seconds=0))
    assert every.messages_sent == 30


def test_a_different_cex_alert_is_sent_at_once() -> None:
    channel = Recording()
    events = [perp(0.0, funding=EXTREME_FUNDING_PER_8H_PCT), perp(30.0, funding=EXTREME_FUNDING_PER_8H_PCT),
              perp(60.0, funding=EXTREME_FUNDING_PER_8H_PCT, basis=BASIS_BLOWOUT_PCT)]
    asyncio.run(cex_runner.run_cex_monitor(Scripted(events), alerts=AlertDispatcher([channel]), print_each_tick=False))
    assert [k for _a, k, _t in channel.sent] == ["funding_extreme", "funding_extreme+basis_premium"]


def test_an_exchange_that_stops_answering_is_reported_and_alerted_once(tmp_path: Path) -> None:
    channel = Recording()
    audit = AuditLogger(tmp_path / "cex.jsonl")
    items = ([perp(0.0), perp(30.0)] + [gap(60.0 + 30 * i, i + 1, since=30.0 * (i + 1)) for i in range(5)]
             + [perp(210.0), perp(240.0), perp(270.0)])
    stats = asyncio.run(cex_runner.run_cex_monitor(Scripted(items), alerts=AlertDispatcher([channel]),
                                                   audit=audit, header="XRP perp", print_each_tick=False))
    audit.close()
    assert (stats.ticks, stats.gaps, stats.alerts_fired, stats.messages_sent) == (5, 5, 3, 2)
    sent, resumed = channel.sent
    assert sent[:2] == (ACTION_ALERT, KIND_SOURCE_GAP)
    assert "No reading for 3 polls in a row (last reading 90s ago): HTTP 503. The contract is NOT being watched." in sent[2]
    assert "(last reading)" in sent[2]
    assert resumed[:2] == (ACTION_ALERT, KIND_SOURCE_RESUMED)
    assert "Readings resumed after 5 failed polls in a row (150s without a reading)." in resumed[2]
    records = audit_records(tmp_path / "cex.jsonl")
    assert [r["kind"] for r in records] == ["tick", "tick", "gap", "gap", "gap", "dispatch", "gap", "gap",
                                            "tick", "tick", "dispatch", "tick"]
    sent_records = [r for r in records if r["kind"] == "dispatch"]
    assert [r["rule"] for r in sent_records] == [KIND_SOURCE_GAP, KIND_SOURCE_RESUMED]
    assert all(r["results"] == [{"channel": "recording", "ok": True, "detail": "recorded"}] for r in sent_records)
    assert resumed[2].startswith("[RESUMED] XRP perp") and sent[2].startswith("[ALERT] XRP perp")


def test_the_exchange_source_puts_failed_polls_into_its_stream(monkeypatch) -> None:
    from memecheck.monitor import cex_source

    answers = iter([
        {"symbol": "PF_XRPUSD", "markPrice": 0.77, "indexPrice": 0.77},   # the eager first fetch, reused for tick 1
        None,                                                              # Kraken silent, or the contract gone
        {"symbol": "PF_XRPUSD", "markPrice": 0},                          # an answer without a usable mark
        {"symbol": "PF_XRPUSD", "markPrice": 0.78, "indexPrice": 0.77},
        None,
    ])
    monkeypatch.setattr(cex_source, "fetch_cex_ticker", lambda symbol: next(answers))
    errors: list[str] = []
    src = cex_source.CexPerpPollSource("xrp", interval_seconds=0.0001, on_error=errors.append)

    async def run() -> list[object]:
        got: list[object] = []
        async for item in src.stream():
            got.append(item)
            if len(got) == 5:
                break
        return got

    first, gap1, gap2, second, gap3 = asyncio.run(run())
    assert (first.mark, second.mark) == (0.77, 0.78)
    assert [g.consecutive_failures for g in (gap1, gap2, gap3)] == [1, 2, 1]
    assert gap1.error == "no ticker for XRP (Kraken did not answer, or no longer lists it)"
    assert gap2.error == "missing or zero mark price"
    assert all(g.seconds_since_last_reading is not None and not g.pool_missing for g in (gap1, gap2, gap3))
    assert errors == [f"poll error: {g.error}" for g in (gap1, gap2, gap3)]


def test_what_is_being_watched_is_named_in_the_gap_alert() -> None:
    assert decide_gap(3, "x").reason.endswith("The pool is NOT being watched.")
    assert decide_gap(3, "x", what="contract").reason.endswith("The contract is NOT being watched.")


# ----------------------------- what the review of 0.8.0 found ---------------


def two_drops() -> list[LiquidityEvent]:
    """Readings 5.3 s apart: a one-step fall of 25% at reading 10, and another at reading 22."""
    levels = [1000.0] * 10 + [750.0] * 12 + [562.5] * 8
    return [reading(5.3 * i, level) for i, level in enumerate(levels)]


def test_a_second_drop_a_minute_after_the_first_is_sent_too() -> None:
    channel = Recording()
    stats = asyncio.run(run_monitor(Scripted(two_drops()), decider=Decider(),
                                    alerts=AlertDispatcher([channel]), print_each_tick=False))
    assert [(a, k) for a, k, _ in channel.sent] == [(ACTION_EXECUTE, KIND_LARGE_EVENT)] * 2
    assert stats.executes_fired == 2 == stats.messages_sent


def test_blind_then_seeing_then_blind_again_is_two_alerts_and_two_all_clears(tmp_path: Path) -> None:
    channel = Recording()
    items = ([reading(0.0, 1000.0)] + [gap(5.0 + 5 * i, i + 1) for i in range(3)]
             + [reading(20.0 + 5 * i, 1000.0) for i in range(4)]
             + [gap(40.0 + 5 * i, i + 1) for i in range(4)]
             + [reading(60.0 + 5 * i, 1000.0) for i in range(3)])
    stats = asyncio.run(run_monitor(Scripted(items), decider=Decider(), alerts=AlertDispatcher([channel]),
                                    print_each_tick=False))
    assert [k for _a, k, _t in channel.sent] == [KIND_SOURCE_GAP, KIND_SOURCE_RESUMED, KIND_SOURCE_GAP, KIND_SOURCE_RESUMED]
    assert "Readings resumed after 3 failed polls in a row" in channel.sent[1][2]
    assert "Readings resumed after 4 failed polls in a row" in channel.sent[3][2]
    assert "liq=" not in channel.sent[1][2]              # the all-clear carries no figures of its own
    assert stats.messages_sent == 4 and stats.alerts_fired == 3       # failures 3; then 3 and 4


def test_one_or_two_failed_polls_are_followed_by_no_all_clear() -> None:
    channel = Recording()
    items = [reading(0.0, 1000.0), gap(5.0, 1), gap(10.0, 2), reading(15.0, 1000.0)]
    asyncio.run(run_monitor(Scripted(items), alerts=AlertDispatcher([channel]), print_each_tick=False))
    assert channel.sent == []


def test_the_all_clear() -> None:
    d = decide_resumed(4, 21.3)
    assert (d.action, d.kind) == (ACTION_ALERT, KIND_SOURCE_RESUMED)
    assert d.reason == "Readings resumed after 4 failed polls in a row (21s without a reading)."
    assert decide_resumed(3, None).reason == "Readings resumed after 3 failed polls in a row."


def test_a_watch_started_on_an_empty_pool_says_so() -> None:
    channel = Recording()
    empty = [reading(5.0 * i, 0.0, price=0.0, base=0.0, quote=0.0) for i in range(4)]
    stats = asyncio.run(run_monitor(Scripted(empty), decider=Decider(), alerts=AlertDispatcher([channel]),
                                    print_each_tick=False))
    assert stats.alerts_fired == 4 and stats.messages_sent == 1
    assert channel.sent[0][:2] == (ACTION_ALERT, KIND_EMPTY_BASELINE)
    assert "already empty when watching started" in channel.sent[0][2]


@pytest.mark.parametrize("answer", [
    {"pairs": {"a": 1}}, {"pair": 5}, {"pair": "x"}, {"pair": {"liquidity": 5, "priceUsd": "1", "priceNative": "1"}},
    {"pair": {"liquidity": "deep"}}, {"pair": {"liquidity": [1, 2]}}, "text", 7, None, [None],
])
def test_no_answer_can_end_the_stream(monkeypatch, answer) -> None:
    src, errors = scripted_source(monkeypatch, [answer, {"pair": ds_pair()}])
    first, second = take(src, 2)
    assert isinstance(first, SourceGap) and first.consecutive_failures == 1
    assert isinstance(second, LiquidityEvent) and second.liquidity_usd > 0
    assert len(errors) == 1 and errors[0].startswith("poll error: ")


def test_a_poll_that_blows_up_is_a_failed_poll(monkeypatch) -> None:
    src, errors = scripted_source(monkeypatch, [])

    def explode():
        raise RuntimeError("anything at all")

    monkeypatch.setattr(src, "_poll", explode)
    assert src._poll_once() is None
    assert errors == ["poll error: unexpected answer (RuntimeError)"]


def test_an_emptied_pool_is_not_swapped_for_another_one(monkeypatch) -> None:
    """With a reading of zero, "at least 1.5 times the current depth" is true of any
    other pool. The source must keep reporting the emptied pool, not hop to a $3 one."""
    looked_up = []
    primary = {"chainId": "base", "dexId": "uniswap", "pairAddress": "0xpool",
               "baseToken": {"symbol": "T"}, "quoteToken": {"symbol": "USDC"}}
    monkeypatch.setattr(source_mod, "fetch_dex_pairs",
                        lambda a, c=None: looked_up.append(a) or (primary, [primary], None))
    served = iter([{"pair": ds_pair()}, {"pair": ds_pair(liquidity={"usd": 0, "base": 0, "quote": 0})},
                   {"pair": ds_pair(liquidity={"usd": 0, "base": 0, "quote": 0})}])
    monkeypatch.setattr(source_mod, "get_json", lambda url, timeout=15: next(served))
    src = DexScreenerPollSource("0xtoken", interval_seconds=0.0001)        # migration resolve is on
    first, second, third = take(src, 3)
    assert (second.liquidity_usd, third.liquidity_usd) == (0.0, 0.0)
    assert looked_up == ["0xtoken"] and src.pool.pair_address == "0xpool"   # resolved once, at start


def test_a_migration_check_that_fails_does_not_cost_the_reading(monkeypatch) -> None:
    src, errors = scripted_source(monkeypatch, [{"pair": ds_pair()}, {"pair": ds_pair(usd=500.0, liquidity={"usd": 500.0, "base": 500.0, "quote": 2.5})}])
    src._enable_migration = True

    def explode(event):
        raise TypeError("an answer in a shape nobody planned for")

    monkeypatch.setattr(src, "_maybe_resolve_migration", explode)
    first, second = take(src, 2)
    assert isinstance(second, LiquidityEvent) and second.liquidity_usd == pytest.approx(500.0)
    assert errors == ["migration check failed (TypeError); still watching the same pool"]


def test_the_migration_notice_names_the_old_pools_starting_depth(monkeypatch) -> None:
    old = {"chainId": "base", "dexId": "uniswap", "pairAddress": "0xoldpool00", "baseToken": {"symbol": "T"}, "quoteToken": {"symbol": "USDC"}}
    new = dict(old, pairAddress="0xnewpool00", dexId="aerodrome")
    resolved = iter([(old, [old], None), (new, [new], None)])
    monkeypatch.setattr(source_mod, "fetch_dex_pairs", lambda a, c=None: next(resolved))
    served = iter([{"pair": ds_pair()},                                              # $2,000 at start
                   {"pair": ds_pair(liquidity={"usd": 600.0, "base": 600.0, "quote": 3.0})},   # under half
                   {"pair": ds_pair(liquidity={"usd": 5000.0, "base": 5000.0, "quote": 25.0})}])  # the candidate
    monkeypatch.setattr(source_mod, "get_json", lambda url, timeout=15: next(served))
    notices: list[str] = []
    src = DexScreenerPollSource("0xtoken", interval_seconds=0.0001, on_error=notices.append)
    take(src, 2)
    (notice,) = notices
    assert notice.startswith("migration: watched pool dropped to $600 (<50% of baseline $2,000); new deepest pool has $5,000.")
    assert src.pool.pair_address == "0xnewpool00"


def test_what_counts_as_a_figure_of_zero() -> None:
    from memecheck.monitor.source import _is_zero, _reports_empty_pool

    assert [_is_zero(x) for x in (0, 0.0, "0", "0.00")] == [True] * 4
    assert [_is_zero(x) for x in (None, False, True, "abc", "", [], 1, "0.1")] == [False] * 8
    assert _reports_empty_pool({"liquidity": {"usd": "abc"}}) is False       # junk is unknown, not zero
    assert _reports_empty_pool({"liquidity": {"usd": 5, "quote": 0}}) is False  # a dollar figure wins
    assert _reports_empty_pool({"liquidity": {"quote": "0"}}) is True


def test_the_figures_of_a_zero_reading() -> None:
    for price in (None, "abc", [], ""):
        ev = _event_from_pair(ds_pair(liquidity={"usd": 0, "base": 0, "quote": 0}, priceUsd=price, priceNative=None), POOL)
        assert (ev.price_usd, ev.quote_price_usd, ev.base_reserve, ev.quote_reserve, ev.liquidity_usd) == (0.0,) * 5
        assert (ev.chain, ev.pair_address, ev.source) == ("base", "0xpool", "dexscreener-poll")


def test_how_long_ago_the_last_reading_was(monkeypatch) -> None:
    clock = {"now": 1000.0}
    monkeypatch.setattr(source_mod.time, "time", lambda: clock["now"])
    src, _errors = scripted_source(monkeypatch, [{"pair": ds_pair()}, {"_error": "HTTP 500"}, {"_error": "HTTP 500"}])

    async def run() -> list[object]:
        got: list[object] = []
        async for item in src.stream():
            got.append(item)
            clock["now"] += 5.0
            if len(got) == 3:
                break
        return got

    reading_, gap1, gap2 = asyncio.run(run())
    assert reading_.ts == 1000.0
    assert (gap1.ts, gap1.seconds_since_last_reading) == (1005.0, 5.0)
    assert (gap2.ts, gap2.seconds_since_last_reading) == (1010.0, 10.0)


def test_an_exchange_source_whose_first_poll_fails_counts_from_one(monkeypatch) -> None:
    from memecheck.monitor import cex_source

    clock = {"now": 500.0}
    monkeypatch.setattr(cex_source.time, "time", lambda: clock["now"])
    answers = iter([{"symbol": "PF_XRPUSD", "markPrice": 0.77}, {"symbol": "PF_XRPUSD", "markPrice": 0.77}, None, None])
    monkeypatch.setattr(cex_source, "fetch_cex_ticker", lambda symbol: next(answers))
    src = cex_source.CexPerpPollSource("XRP", interval_seconds=0.0001)
    src._first_ticker = None                 # as if the eager first fetch had been used up

    async def run() -> list[object]:
        got: list[object] = []
        async for item in src.stream():
            got.append(item)
            clock["now"] += 30.0
            if len(got) == 3:
                break
        return got

    first, gap1, gap2 = asyncio.run(run())
    assert first.mark == 0.77
    assert [(g.consecutive_failures, g.seconds_since_last_reading) for g in (gap1, gap2)] == [(1, 30.0), (2, 60.0)]

    never = cex_source.CexPerpPollSource.__new__(cex_source.CexPerpPollSource)
    never._symbol, never._interval, never._on_error, never._first_ticker, never._last_error = "XRP", 0.0001, lambda m: None, None, ""
    monkeypatch.setattr(cex_source, "fetch_cex_ticker", lambda symbol: None)

    async def first_item() -> object:
        async for item in never.stream():
            return item

    start = asyncio.run(first_item())
    assert (start.consecutive_failures, start.seconds_since_last_reading) == (1, None)


def test_the_price_since_the_start_and_a_start_without_a_price() -> None:
    state = MonitorState()
    state.add(reading(0.0, 2000.0, price=2.0, base=1000.0, quote=1000.0))
    state.add(reading(5.0, 2000.0, price=1.5, base=1000.0, quote=1000.0))
    m = Decider().decide(state).metrics
    assert m["price_vs_baseline_pct"] == pytest.approx(-25.0) and m["invariant_vs_baseline_pct"] == pytest.approx(0.0)
    unpriced = MonitorState()
    unpriced.add(reading(0.0, 2000.0, price=0.0, base=1000.0, quote=1000.0))
    unpriced.add(reading(5.0, 1900.0, price=1.0, base=1000.0, quote=1000.0))
    m = Decider().decide(unpriced).metrics                # a start price of zero: no percentage, and no crash
    assert m["price_vs_baseline_pct"] is None and "invariant_vs_baseline_pct" in m
    lone = MonitorState()
    assert set(Decider().decide(lone).metrics) >= {"price_vs_baseline_pct", "invariant_vs_baseline_pct"}


def test_gaps_update_the_last_decision_and_print_only_once_they_are_an_alert(capsys) -> None:
    items = [reading(0.0, 1000.0)] + [gap(5.0 + 5 * i, i + 1) for i in range(4)]
    stats = asyncio.run(run_monitor(Scripted(items), decider=Decider(), print_each_tick=True))
    assert (stats.last_decision.action, stats.last_decision.kind) == (ACTION_ALERT, KIND_SOURCE_GAP)
    out = capsys.readouterr().out
    assert out.count("⚠ ALERT") == 2                     # failures 3 and 4, not 1 and 2
    short = asyncio.run(run_monitor(Scripted(items[:3]), decider=Decider(), print_each_tick=False))
    assert short.last_decision.action == ACTION_NONE and short.last_decision.metrics["consecutive_failures"] == 2
    cex = asyncio.run(cex_runner.run_cex_monitor(Scripted([perp(0.0)] + [gap(30.0 * (i + 1), i + 1) for i in range(3)]),
                                                 print_each_tick=True))
    assert cex.last_decision.kind == KIND_SOURCE_GAP and capsys.readouterr().out.count("[ALERT]") == 1


def test_an_exchange_that_never_answered_can_still_be_alerted_about() -> None:
    channel = Recording()
    stats = asyncio.run(cex_runner.run_cex_monitor(Scripted([gap(30.0 * (i + 1), i + 1, since=None) for i in range(3)]),
                                                   alerts=AlertDispatcher([channel]), print_each_tick=False))
    assert (stats.ticks, stats.gaps, stats.messages_sent) == (0, 3, 1)
    assert "no reading yet" in channel.sent[0][2] and "liq=" not in channel.sent[0][2]


def test_the_time_an_alert_took_to_send_is_recorded() -> None:
    class Slow(Recording):
        def send_sync(self, decision, event, header):
            import time
            time.sleep(0.02)
            return super().send_sync(decision, event, header)

    class Latency:
        def __init__(self) -> None:
            self.samples = []

        def add(self, sample) -> None:
            self.samples.append(sample)

    recorder = Latency()
    tape = [reading(0.0, 1000.0), reading(5.0, 300.0)]
    asyncio.run(run_monitor(Scripted(tape), decider=Decider(), alerts=AlertDispatcher([Slow()]),
                            print_each_tick=False, latency_recorder=recorder))
    quiet, alerted = recorder.samples
    assert quiet.dispatch_s is None
    assert 0.015 < alerted.dispatch_s < 5.0 and alerted.total_s >= alerted.dispatch_s


def test_the_reading_buffer_covers_the_five_minute_rule_at_any_interval() -> None:
    assert state_for_interval(5.0).buffer_size == 512                     # 512 readings x 5 s is 43 minutes
    fast = state_for_interval(0.25)
    assert fast.buffer_size * 0.25 >= 600.0                               # the rule looks back up to 600 s
    for i in range(2500):
        fast.add(reading(0.25 * i, 1000.0))
    assert fast.windowed_delta_pct(300) == pytest.approx(0.0)
    small = MonitorState()                                                # the default 512 would not reach
    for i in range(2500):
        small.add(reading(0.25 * i, 1000.0))
    assert small.windowed_delta_pct(300) is None


def test_cex_watch_with_an_interval_it_cannot_use_exits_3(monkeypatch, capsys) -> None:
    from memecheck.monitor import cex_source

    monkeypatch.setattr(cex_source, "fetch_cex_ticker", lambda symbol: {"symbol": "PF_XRPUSD", "markPrice": 1.0})
    assert cex_runner.run_cex_watch_cli("XRP", side=None, interval=0, max_ticks=1) == 3
    assert capsys.readouterr().err.strip() == "cex-watch: interval_seconds must be positive"


# ----------------------------- the second review of 0.8.0 -------------------


class Failing(AlertChannel):
    """A push channel that fails its first `fail_first` sends, then delivers."""

    name = "failing"

    def __init__(self, fail_first: int) -> None:
        self.fail_first = fail_first
        self.attempts = 0
        self.delivered: list[tuple[str, Optional[str]]] = []

    def send_sync(self, decision: Decision, event: LiquidityEvent, header: str) -> DispatchResult:
        self.attempts += 1
        if self.attempts <= self.fail_first:
            return DispatchResult(channel=self.name, ok=False, detail="HTTP 503")
        self.delivered.append((decision.action, decision.kind))
        return DispatchResult(channel=self.name, ok=True, detail="HTTP 200")


class ImmediateDispatcher(AlertDispatcher):
    """For simulated time only. A whole scripted run can finish before a worker thread starts."""

    async def dispatch(self, decision, event, header, only=None):
        return [ch.send_sync(decision, event, header) for ch in self._channels
                if only is None or ch.name in only]


def test_a_push_that_failed_is_tried_again_and_the_other_channels_are_left_alone(tmp_path: Path) -> None:
    """0.7.2 sent on every tick, so a push that timed out was followed by another one
    five seconds later. With a repeat time of five minutes the first try must not be
    the only one. The channel that took the alert is not sent it again."""
    good, bad = Recording(), Failing(fail_first=2)
    audit = AuditLogger(tmp_path / "run.jsonl")
    tape = under_the_floor_tape()[:16]                  # under the floor from tick 11 to tick 16
    stats = asyncio.run(run_monitor(Scripted(tape), decider=Decider(), audit=audit,
                                    alerts=ImmediateDispatcher([good, bad]), print_each_tick=False))
    audit.close()
    assert len(good.sent) == 1                          # once, as before
    assert bad.attempts == 3 and bad.delivered == [(ACTION_EXECUTE, KIND_CRITICAL_FLOOR)]
    assert (stats.messages_sent, stats.retries, stats.executes_fired) == (1, 2, 6)
    sent = [r for r in audit_records(tmp_path / "run.jsonl") if r["kind"] == "dispatch"]
    assert [r["tick"] for r in sent] == [11, 12, 13]    # then nothing: every channel has it
    assert [r.get("retry_for") for r in sent] == [None, ["failing"], ["failing"]]
    assert [[c["channel"] for c in r["results"]] for r in sent] == [["recording", "failing"], ["failing"], ["failing"]]
    assert [r["results"][-1]["ok"] for r in sent] == [False, False, True]


def test_a_channel_that_never_delivers_is_tried_on_every_poll_as_it_was() -> None:
    good, dead = Recording(), Failing(fail_first=10 ** 9)
    stats = asyncio.run(run_monitor(Scripted(under_the_floor_tape()[:40]), decider=Decider(),
                                    alerts=ImmediateDispatcher([good, dead]), print_each_tick=False))
    assert stats.executes_fired == 30 == dead.attempts          # one try per poll, as 0.7.2 made
    assert len(good.sent) == 1 and (stats.messages_sent, stats.retries) == (1, 29)


@pytest.mark.parametrize("down_for, alert_for", [(4, 6), (5, 6), (1, 2), (7, 9), (3, 3)])
def test_an_alert_gets_through_on_the_first_poll_after_the_channel_is_back(down_for, alert_for) -> None:
    """The fourth review's case: the push channel is down for the first polls of an alert
    that holds a little longer. 0.7.2 sent on every poll, so it delivered on the first poll
    after the channel came back. A wait that doubled between tries delivered later, or (down
    for four polls, alert for six) not at all."""
    bad = Failing(fail_first=down_for)
    tape = under_the_floor_tape()[:10 + alert_for] + [reading(500.0 + 5 * i, 1000.0) for i in range(6)]
    stats = asyncio.run(run_monitor(Scripted(tape), decider=Decider(),
                                    alerts=ImmediateDispatcher([bad]), print_each_tick=False))
    if down_for < alert_for:
        assert bad.delivered == [(ACTION_EXECUTE, KIND_CRITICAL_FLOOR)]
        assert bad.attempts == down_for + 1 and stats.retries == down_for      # one try per poll, then it has it
    else:
        assert bad.delivered == [] and bad.attempts == alert_for               # tried on every poll it held


def test_an_alert_that_went_away_owes_nothing() -> None:
    bad = Failing(fail_first=10 ** 9)
    tape = [reading(0.0, 1000.0), reading(5.0, 400.0)] + [reading(10.0 + 5 * i, 1000.0) for i in range(6)]
    stats = asyncio.run(run_monitor(Scripted(tape), decider=Decider(), alerts=AlertDispatcher([bad]),
                                    print_each_tick=False))
    assert bad.attempts == 1 and (stats.messages_sent, stats.retries) == (1, 0)


def test_a_channel_that_raises_has_failed_to_deliver_and_the_watch_goes_on() -> None:
    class Broken(Recording):
        name = "broken"

        def send_sync(self, decision, event, header):
            raise OSError("stderr is gone")

    good, broken = Recording(), Broken()
    stats = asyncio.run(run_monitor(Scripted(under_the_floor_tape()[:13]), decider=Decider(),
                                    alerts=AlertDispatcher([good, broken]), print_each_tick=False))
    assert stats.ticks == 13 and len(good.sent) == 1 and (stats.messages_sent, stats.retries) == (1, 1)

    async def one() -> list[DispatchResult]:
        return await AlertDispatcher([good, broken]).dispatch(
            Decision(ACTION_ALERT, "r", {}, "x"), reading(0.0, 1.0), "T")

    results = asyncio.run(one())
    assert [(r.channel, r.ok) for r in results] == [("recording", True), ("broken", False)]
    assert results[1].detail == "OSError: stderr is gone"


def test_the_dispatcher_can_send_to_named_channels_only() -> None:
    a, b = Recording(), Failing(fail_first=0)

    async def send(only):
        return await AlertDispatcher([a, b]).dispatch(Decision(ACTION_ALERT, "r", {}, "x"), reading(0.0, 1.0), "T", only=only)

    assert [r.channel for r in asyncio.run(send(None))] == ["recording", "failing"]
    assert [r.channel for r in asyncio.run(send(["failing"]))] == ["failing"]
    assert asyncio.run(send([])) == [] and asyncio.run(send(["nobody"])) == []
    assert (len(a.sent), b.attempts) == (1, 2)


def test_the_gate_keeps_count_of_who_still_owes_an_alert() -> None:
    gate = AlertGate(repeat_seconds=300.0)
    floor = Decision(ACTION_EXECUTE, "r", {}, KIND_CRITICAL_FLOOR)
    ok, failed = DispatchResult("a", True, ""), DispatchResult("b", False, "")
    assert gate.owed(floor) == []
    assert gate.should_send(floor, 0.0) is True
    gate.delivered(floor, [ok, failed, DispatchResult("c", False, "")])
    assert gate.owed(floor) == ["b", "c"]
    gate.delivered(floor, [DispatchResult("b", True, ""), DispatchResult("c", False, "")])     # a retry
    assert gate.owed(floor) == ["c"]
    gate.delivered(floor, [DispatchResult("c", True, "")])
    assert gate.owed(floor) == []
    # an alert that goes away takes its debts with it
    gate.delivered(floor, [failed])
    for t in (5.0, 10.0, 15.0):
        gate.should_send(Decision(ACTION_NONE), t)
    assert gate.owed(floor) == [] and gate.should_send(floor, 20.0) is True


def test_forgetting_an_alert_makes_it_new() -> None:
    gate = AlertGate(repeat_seconds=300.0)
    blind = Decision(ACTION_ALERT, "r", {}, KIND_SOURCE_GAP)
    assert gate.should_send(blind, 0.0) is True
    assert gate.should_send(blind, 5.0) is False and gate.should_send(blind, 10.0) is False
    gate.delivered(blind, [DispatchResult("b", False, "")])
    gate.forget(ACTION_ALERT, KIND_SOURCE_GAP)
    assert gate.owed(blind) == [] and gate.held_back(blind) == 0
    assert gate.should_send(blind, 15.0) is True
    gate.forget(ACTION_ALERT, "never seen")             # nothing to forget is not an error


def test_an_alert_seen_again_starts_its_count_of_absences_afresh() -> None:
    gate = AlertGate(repeat_seconds=300.0)              # forgets after 3 decisions in a row without the alert
    drop = Decision(ACTION_EXECUTE, "r", {}, KIND_LARGE_EVENT)
    quiet = Decision(ACTION_NONE)
    assert gate.should_send(drop, 0.0) is True
    script = [quiet, quiet, drop, quiet, quiet, drop, quiet, quiet, drop]
    assert [gate.should_send(d, 5.0 * (i + 1)) for i, d in enumerate(script)] == [False] * 9
    assert gate.held_back(drop) == 3
    # and what was held back belongs to the alert that was forgotten, not to the next one
    for t in (50.0, 55.0, 60.0):
        gate.should_send(quiet, t)
    assert gate.should_send(drop, 65.0) is True and gate.held_back(drop) == 0
    assert gate.should_send(drop, 70.0) is False
    for t in (75.0, 80.0, 85.0):
        gate.should_send(quiet, t)
    assert gate.should_send(drop, 90.0) is True and gate.held_back(drop) == 0


# ----------------------------- the all-clear --------------------------------


def test_the_all_clear_waits_for_readings_in_a_row() -> None:
    assert RESUME_AFTER == 3
    episode = GapEpisode()
    assert episode.reading() is None and not episode.open            # nothing to clear
    episode.failed_poll(1, 5.0, alerted=False)
    episode.failed_poll(2, 10.0, alerted=False)
    assert episode.reading() is None and not episode.open            # two failed polls never were an alert
    for n in (1, 2, 3, 4):
        episode.failed_poll(n, 5.0 * n, alerted=n >= 3)
    assert episode.open
    assert episode.reading() is None and episode.reading() is None
    done = episode.reading()
    assert done.reason == "Readings resumed after 4 failed polls in a row (20s without a reading)."
    assert done.metrics == {"failed_polls": 4, "stretches": 1, "seconds_blind": 20.0}
    assert not episode.open and episode.reading() is None            # said once


def test_a_source_that_answers_once_between_failures_is_one_episode() -> None:
    episode = GapEpisode()
    for n in (1, 2, 3):
        episode.failed_poll(n, 5.0 * n, alerted=n >= 3)
    assert episode.reading() is None                                  # one answer...
    for n in (1, 2, 3):
        episode.failed_poll(n, 5.0 * n, alerted=n >= 3)               # ...and blind again
    assert episode.reading() is None and episode.reading() is None
    episode.failed_poll(1, 5.0, alerted=False)                        # two readings, then a failed poll: not stable yet
    episode.failed_poll(2, 10.0, alerted=False)
    assert episode.open
    assert episode.reading() is None and episode.reading() is None
    done = episode.reading()
    assert done.reason == "Readings resumed after 8 failed polls in 3 stretches."
    assert done.kind == KIND_SOURCE_RESUMED and done.action == ACTION_ALERT


def test_failed_polls_before_the_alert_belong_to_no_episode() -> None:
    episode = GapEpisode()
    episode.failed_poll(1, 5.0, alerted=False)
    episode.failed_poll(2, 10.0, alerted=False)
    assert episode.reading() is None
    for n in (1, 2, 3):
        episode.failed_poll(n, 5.0 * n, alerted=n >= 3)
    episode.reading(), episode.reading()
    assert episode.reading().reason == "Readings resumed after 3 failed polls in a row (15s without a reading)."
    assert GapEpisode(resume_after=1).reading() is None
    at_once = GapEpisode(resume_after=1)
    at_once.failed_poll(3, None, alerted=True)
    assert at_once.reading().reason == "Readings resumed after 3 failed polls in a row."
    assert decide_resumed(3).reason == "Readings resumed after 3 failed polls in a row."


def flapping(cycles: int, step: float = 5.0) -> list[object]:
    """One reading, then `cycles` times: three failed polls and a single reading."""
    items: list[object] = [reading(0.0, 1000.0)]
    t = 0.0
    for _ in range(cycles):
        for n in (1, 2, 3):
            t += step
            items.append(gap(t, n))
        t += step
        items.append(reading(t, 1000.0))
    return items


def test_a_flapping_source_is_one_standing_alert_and_one_all_clear() -> None:
    """Three failed polls, one answer, three failed polls, one answer... Each run of
    three is an alert decision. It is sent once and repeated at the repeat time, and
    the all-clear comes when the source has answered three times in a row, not after
    every single answer."""
    channel = Recording()
    items = flapping(6)                                  # 24 polls, 120 s
    end = items[-1].ts
    items += [reading(end + 5.0, 1000.0), reading(end + 10.0, 1000.0)]
    stats = asyncio.run(run_monitor(Scripted(items), decider=Decider(), alerts=AlertDispatcher([channel]),
                                    print_each_tick=False))
    assert [k for _a, k, _t in channel.sent] == [KIND_SOURCE_GAP, KIND_SOURCE_RESUMED]
    assert "Readings resumed after 18 failed polls in 6 stretches." in channel.sent[1][2]
    assert (stats.alerts_fired, stats.messages_sent, stats.gaps) == (6, 2, 18)
    # it goes on for longer than the repeat time: the alert is sent again, still with no all-clear
    channel = Recording()
    asyncio.run(run_monitor(Scripted(flapping(20)), decider=Decider(), alerts=AlertDispatcher([channel]),
                            print_each_tick=False))          # 400 s
    assert [k for _a, k, _t in channel.sent] == [KIND_SOURCE_GAP, KIND_SOURCE_GAP]
    # the exchange watch behaves the same way
    channel = Recording()
    cex_items = [perp(0.0)]
    for cycle in range(4):
        cex_items += [gap(30.0 * (4 * cycle + n), n) for n in (1, 2, 3)] + [perp(30.0 * (4 * cycle + 4))]
    cex_items += [perp(30.0 * 17), perp(30.0 * 18)]
    asyncio.run(cex_runner.run_cex_monitor(Scripted(cex_items), alerts=AlertDispatcher([channel]),
                                           print_each_tick=False, alert_repeat_seconds=3600.0))
    assert [k for _a, k, _t in channel.sent] == [KIND_SOURCE_GAP, KIND_SOURCE_RESUMED]
    assert "Readings resumed after 12 failed polls in 4 stretches." in channel.sent[1][2]


def test_after_an_all_clear_the_next_blindness_is_sent_at_once(monkeypatch) -> None:
    """Whatever the two thresholds are: once "readings resumed" has gone out, a source
    that fails again must not be held back as a repeat of the earlier alert."""
    for module in (runner_mod, cex_runner):
        monkeypatch.setattr(module, "GapEpisode", lambda: GapEpisode(resume_after=1))
    items = ([reading(0.0, 1000.0)] + [gap(5.0 * n, n) for n in (1, 2, 3)] + [reading(20.0, 1000.0)]
             + [gap(20.0 + 5.0 * n, n) for n in (1, 2, 3)])
    channel = Recording()
    asyncio.run(run_monitor(Scripted(items), decider=Decider(), alerts=AlertDispatcher([channel]),
                            print_each_tick=False))
    assert [k for _a, k, _t in channel.sent] == [KIND_SOURCE_GAP, KIND_SOURCE_RESUMED, KIND_SOURCE_GAP]
    missing = ([reading(0.0, 1000.0)] + [gap(5.0 * n, n, missing=True) for n in (1, 2, 3)] + [reading(20.0, 1000.0)]
               + [gap(20.0 + 5.0 * n, n, missing=True) for n in (1, 2, 3)])
    channel = Recording()
    asyncio.run(run_monitor(Scripted(missing), decider=Decider(), alerts=AlertDispatcher([channel]),
                            print_each_tick=False))
    assert [k for _a, k, _t in channel.sent] == [KIND_POOL_MISSING, KIND_SOURCE_RESUMED, KIND_POOL_MISSING]
    cex_items = ([perp(0.0)] + [gap(30.0 * n, n) for n in (1, 2, 3)] + [perp(120.0)]
                 + [gap(120.0 + 30.0 * n, n) for n in (1, 2, 3)])
    channel = Recording()
    asyncio.run(cex_runner.run_cex_monitor(Scripted(cex_items), alerts=AlertDispatcher([channel]),
                                           print_each_tick=False, alert_repeat_seconds=3600.0))
    assert [k for _a, k, _t in channel.sent] == [KIND_SOURCE_GAP, KIND_SOURCE_RESUMED, KIND_SOURCE_GAP]


def test_the_all_clear_is_printed_once_and_only_when_due(capsys) -> None:
    items = [reading(0.0, 1000.0)] + [gap(5.0 * n, n) for n in (1, 2, 3)] + [reading(20.0 + 5 * i, 1000.0) for i in range(5)]
    asyncio.run(run_monitor(Scripted(items), decider=Decider(), print_each_tick=True))     # no channels at all
    out = capsys.readouterr().out
    assert out.count("Readings resumed after 3 failed polls in a row") == 1 and out.count("⚠ ALERT") == 1
    lines = out.splitlines()
    resumed_at = next(i for i, line in enumerate(lines) if "Readings resumed" in line)
    assert sum(1 for line in lines[:resumed_at] if "│" in line) == 3      # the first reading and two more before it
    quiet = [perp(30.0 * i) for i in range(6)]
    asyncio.run(cex_runner.run_cex_monitor(Scripted(quiet), print_each_tick=True))
    assert "[OK]" not in capsys.readouterr().out                           # no gap, no all-clear
    cex_items = [perp(0.0)] + [gap(30.0 * n, n) for n in (1, 2, 3)] + [perp(120.0 + 30 * i) for i in range(4)]
    asyncio.run(cex_runner.run_cex_monitor(Scripted(cex_items), print_each_tick=True))
    assert capsys.readouterr().out.count("[OK]") == 1


def test_news_is_labelled_as_news(monkeypatch) -> None:
    ev = reading(0.0, 1200.0)
    assert _format_alert(decide_resumed(3, 15.0), ev, "T/USDC").startswith("[RESUMED] T/USDC\n")
    assert _format_alert(decide_baseline_taken(1200.0), ev, "T/USDC").startswith("[WATCHING] T/USDC\n")
    assert _format_alert(decide_gap(3, "x"), ev, "T/USDC").startswith("[ALERT] T/USDC\n")
    floor = Decision(ACTION_EXECUTE, "r", {}, KIND_CRITICAL_FLOOR)
    assert _format_alert(floor, ev, "T/USDC").startswith("[EXECUTE] T/USDC\n")
    posted = []
    monkeypatch.setattr(alert_mod, "_post", lambda url, body, headers, timeout=10: posted.append(headers) or (True, "HTTP 200"))
    ntfy = NtfyAlertChannel("topic")
    for decision in (decide_resumed(3, 15.0), decide_gap(3, "x"), floor):
        assert ntfy.send_sync(decision, ev, "T/USDC").ok is True
    assert [(h["Title"], h["Tags"], h["Priority"]) for h in posted] == [
        ("memecheck RESUMED", "white_check_mark", "3"),
        ("memecheck ALERT", "warning", "3"),
        ("memecheck EXECUTE", "rotating_light", "5"),
    ]


# ----------------------------- a watch started before the pool is funded ----


def test_a_watch_started_on_an_empty_pool_takes_its_baseline_when_liquidity_arrives() -> None:
    """0.7.2 skipped an empty pool's readings and so measured from the first funded
    one. The rules must still work for a watch that was started early."""
    channel = Recording()
    levels = [0.0, 0.0, 1000.0, 1000.0, 1000.0, 400.0]
    tape = [reading(5.0 * i, level, price=1.0 if level else 0.0) for i, level in enumerate(levels)]
    stats = asyncio.run(run_monitor(Scripted(tape), decider=Decider(), alerts=AlertDispatcher([channel]),
                                    print_each_tick=False))
    assert [k for _a, k, _t in channel.sent] == [KIND_EMPTY_BASELINE, KIND_BASELINE_TAKEN, KIND_CRITICAL_FLOOR]
    empty, taken, floor = (text for _a, _k, text in channel.sent)
    assert "no rule can fire until some arrives" in empty
    assert taken.startswith("[WATCHING] ") and "Liquidity has arrived. The rules measure from this reading on." in taken
    assert "liq=$1.00K" in taken
    assert "Liquidity at 40% of L0 (critical floor 50%)" in floor
    assert (stats.alerts_fired, stats.executes_fired, stats.messages_sent) == (2, 1, 3)
    assert stats.last_decision.metrics["delta_vs_baseline_pct"] == pytest.approx(-60.0)


def test_a_pool_emptied_and_refilled_keeps_its_first_baseline() -> None:
    channel = Recording()
    levels = [1000.0, 1000.0, 0.0, 0.0, 300.0]
    tape = [reading(5.0 * i, level) for i, level in enumerate(levels)]
    stats = asyncio.run(run_monitor(Scripted(tape), decider=Decider(), alerts=AlertDispatcher([channel]),
                                    print_each_tick=False))
    assert KIND_BASELINE_TAKEN not in [k for _a, k, _t in channel.sent]
    assert stats.executes_fired == 3 and stats.last_decision.metrics["delta_vs_baseline_pct"] == pytest.approx(-70.0)


def test_a_tape_that_starts_empty_is_measured_from_its_first_funded_row() -> None:
    levels = [0.0, 0.0, 2000.0, 2000.0, 900.0]
    got = decisions(MonitorState(), [reading(5.0 * i, level) for i, level in enumerate(levels)])
    assert [d.kind for d in got] == [KIND_EMPTY_BASELINE, KIND_EMPTY_BASELINE, None, None, KIND_CRITICAL_FLOOR]
    assert got[-1].action == ACTION_EXECUTE


# ----------------------------- readings that are not numbers ----------------


def test_a_figure_that_is_not_a_number_is_not_a_reading() -> None:
    nan, inf = float("nan"), float("inf")
    # a price that is nothing, text, zero or not-a-number: no reading (a failed poll, which alerts at three)
    for name in ("priceUsd", "priceNative"):
        for odd in (nan, "abc", 10 ** 400, 0, None, [1]):
            assert _event_from_pair(ds_pair(**{name: odd}), POOL) is None, (name, odd)
    # a dollar price beyond any float gives a liquidity beyond any float: no reading either
    for odd in (inf, "1e999"):
        assert _event_from_pair(ds_pair(priceUsd=odd), POOL) is None, odd
    # reserves that are not numbers: the pool's dollar figure is used instead, as for a pool that gives none
    for base, quote in ((2000.0, nan), (inf, 10.0), (-2000.0, 10.0), (2000.0, 10 ** 400), ("x", 10.0)):
        ev = _event_from_pair(ds_pair(liquidity={"usd": 2000.0, "base": base, "quote": quote}), POOL)
        assert (ev.liquidity_usd, ev.base_reserve, ev.quote_reserve) == pytest.approx((2000.0, 2000.0, 10.0)), (base, quote)
    # a dollar figure that is not a number, and no reserves to fall back on: no reading
    for usd in (nan, inf, 10 ** 400, "1e999", "abc"):
        assert _event_from_pair(ds_pair(liquidity={"usd": usd}), POOL) is None, usd
    # ... but with good reserves the dollar figure is not needed
    for usd in (nan, inf, -5, None):
        ev = _event_from_pair(ds_pair(liquidity={"usd": usd, "base": 2000.0, "quote": 10.0}), POOL)
        assert ev.liquidity_usd == pytest.approx(2000.0) and "empty_pool" not in ev.raw, usd
    # finite figures that multiply to more than a float holds: not a reading (it would be a baseline of infinity)
    assert _event_from_pair(ds_pair(priceUsd="1e300", liquidity={"usd": 5.0, "base": 1.0, "quote": 1e300}), POOL) is None


def as_0_7_2_read_the_pool(pair: dict) -> Optional[float]:
    """The liquidity 0.7.2's `derive_reserves` and `_event_from_pair` made of a poll, their arithmetic copied."""
    liq = pair.get("liquidity") or {}
    try:
        price_usd = float(pair["priceUsd"]) if pair.get("priceUsd") is not None else None
        price_native = float(pair["priceNative"]) if pair.get("priceNative") is not None else None
    except (TypeError, ValueError):
        return None
    if not price_usd or not price_native or price_native == 0:
        return None
    quote_price = price_usd / price_native
    base, quote = liq.get("base"), liq.get("quote")
    if base and quote:
        try:
            float(base)
            return 2 * float(quote) * quote_price
        except (TypeError, ValueError):
            pass
    if liq.get("usd"):
        try:
            return 2 * (float(liq["usd"]) / (2 * quote_price)) * quote_price
        except (TypeError, ValueError, ZeroDivisionError):
            return None
    return None


def test_figures_that_put_the_liquidity_at_zero_or_below_are_a_drained_pool() -> None:
    """The fifth review: a quote reserve of "0" or -0.5 next to a healthy dollar figure was
    passed over and the dollar figure read, and a negative price made the poll a failed one.
    0.7.2 computed with these, came out at zero or below, and was under its floor at once.
    They are a reading of zero now: EXECUTE on that poll, as it was."""
    inf = float("inf")
    odd_polls = [ds_pair(liquidity={"usd": 2000.0, "base": 2000.0, "quote": quote})
                 for quote in ("0", -0.5, -10.0, "-1e999", -inf, "-0.5")]
    odd_polls += [ds_pair(priceUsd=-1.0), ds_pair(priceUsd="-0.5"), ds_pair(priceNative=-1.0),
                  ds_pair(priceNative=inf), ds_pair(priceNative="1e999"), ds_pair(priceUsd="-1e999"),
                  ds_pair(liquidity={"usd": -5}), ds_pair(liquidity={"usd": "-1e999"})]
    for poll in odd_polls:
        before = as_0_7_2_read_the_pool(poll)
        assert before is not None and before <= 0, poll
        ev = _event_from_pair(poll, POOL)
        assert ev is not None and ev.liquidity_usd == 0.0 and ev.raw["empty_pool"] is True, poll
        assert ev.raw["why"] == "the figures put the liquidity at zero or below"
        assert math.isfinite(ev.price_usd) and ev.price_usd >= 0, poll           # never "$-inf" in the tick row
        # on a watch that has its baseline, that poll is an EXECUTE at once
        got = decisions(MonitorState(), [reading(0.0, 2000.0), reading(5.0, 2000.0), dataclasses.replace(ev, ts=10.0)])
        assert (got[-1].action, got[-1].kind) == (ACTION_EXECUTE, KIND_CRITICAL_FLOOR), poll
    # two negative prices give a quote token priced above zero: an ordinary reading, as it was
    ordinary = _event_from_pair(ds_pair(priceUsd="-0.5", priceNative="-0.005"), POOL)
    assert ordinary.liquidity_usd == pytest.approx(2000.0) and "empty_pool" not in ordinary.raw
    # `true` for a reserve is 1, as it was: a reading, far under the floor
    assert _event_from_pair(ds_pair(liquidity={"usd": 2000.0, "base": 2000.0, "quote": True}), POOL).liquidity_usd == 200.0
    # a reading of zero is never the baseline, so it cannot blind the rules afterwards
    first = dataclasses.replace(_event_from_pair(ds_pair(priceUsd=-1.0), POOL), ts=0.0)
    later = decisions(MonitorState(), [first, reading(5.0, 2000.0), reading(10.0, 2000.0), reading(15.0, 900.0)])
    assert [d.kind for d in later] == [KIND_EMPTY_BASELINE, None, None, KIND_CRITICAL_FLOOR]     # measured from 2000
    assert later[-1].metrics["delta_vs_baseline_pct"] == pytest.approx(-55.0)


def test_the_copy_of_0_7_2_s_arithmetic_in_the_source_is_the_copy_in_this_file() -> None:
    """`_liquidity_as_0_7_2_worked_it_out` decides which polls are a drained pool. It is checked
    here against the arithmetic copied from the tag, over every pairing of odd figures."""
    from memecheck.monitor.source import _liquidity_as_0_7_2_worked_it_out as in_the_source

    odd = [None, True, False, 0, 1, -1, 5.0, "x", "12.5", "", [], {}, float("nan"), float("inf"), float("-inf"),
           1e30, -1e30, "1e999", "-1e999", "0", 0.0, -0.5, "-0.5", 1e-9, 1e308]
    compared = 0
    for field in ("priceUsd", "priceNative", "usd", "base", "quote"):
        for first in odd:
            for second in (odd if field in ("base", "quote") else [None]):
                poll = ds_pair()
                if field in ("priceUsd", "priceNative"):
                    poll[field] = first
                else:
                    poll["liquidity"][field] = first
                    if second is not None:
                        poll["liquidity"]["quote" if field == "base" else "usd"] = second
                want, got = as_0_7_2_read_the_pool(poll), in_the_source(poll)
                compared += 1
                assert (want is None) == (got is None), (field, first, second)
                if want is not None:
                    assert got == want or (got != got and want != want), (field, first, second)
    assert compared > 1000


def test_both_shapes_of_the_pair_answer_are_read(monkeypatch) -> None:
    src, errors = scripted_source(monkeypatch, [
        {"pair": ds_pair()},
        {"pairs": [ds_pair(usd=1500.0)]},                          # the list form
        {"pair": None, "pairs": [ds_pair(usd=1200.0), ds_pair(usd=1.0)]},
        {"pairs": []},
    ])
    first, second, third, fourth = take(src, 4)
    assert all(isinstance(item, LiquidityEvent) for item in (first, second, third))
    assert isinstance(fourth, SourceGap) and fourth.pool_missing is True
    assert errors == ["poll error: empty pair payload"]


# ----------------------------- the exchange answers oddly -------------------


@pytest.mark.parametrize("answer", [
    [1, 2], "text", 7, None, {"tickers": "abc"}, {"tickers": [None]}, {"tickers": [5, "x", []]},
    {"tickers": {"symbol": "PF_XRPUSD"}}, {"tickers": [{"symbol": "PF_ETHUSD"}]}, {"_error": "HTTP 503"},
])
def test_no_ticker_answer_can_raise(monkeypatch, answer) -> None:
    from memecheck.common import cex_health, funding

    monkeypatch.setattr(cex_health, "get_json", lambda url: answer)
    monkeypatch.setattr(funding, "get_json", lambda url, **kw: answer)
    assert cex_health.fetch_cex_ticker("XRP") is None
    assert funding.fetch_kraken_funding("XRP") is None


def test_a_ticker_among_junk_is_still_found(monkeypatch) -> None:
    from memecheck.common import cex_health

    ticker = {"symbol": "PF_XRPUSD", "markPrice": 1.16}
    monkeypatch.setattr(cex_health, "get_json", lambda url: {"tickers": [None, 5, {"symbol": "PF_XBTUSD"}, ticker]})
    assert cex_health.fetch_cex_ticker("xrp") == ticker


@pytest.mark.parametrize("rate, mark", [
    (10 ** 400, 1.0), (1.0, 10 ** 400), ("1e999", 1.0), (float("nan"), 1.0), (1.0, float("inf")),
    (1.0, 0), (1.0, -1.0), ("x", 1.0), (None, 1.0), ([1], 1.0),
])
def test_a_funding_figure_that_is_not_a_number_is_no_funding_rate(monkeypatch, rate, mark) -> None:
    from memecheck.common import funding

    answer = {"tickers": [{"symbol": "PF_XRPUSD", "fundingRate": rate, "markPrice": mark}]}
    monkeypatch.setattr(funding, "get_json", lambda url, **kw: answer)
    assert funding.fetch_kraken_funding("XRP") is None


def test_whichever_exchange_answers_a_rate_that_is_not_finite_is_no_rate(monkeypatch) -> None:
    from memecheck.common import funding
    from memecheck.common.funding import FundingRateResult

    def source(rate, mark=1.0, nxt=None):
        return lambda symbol: FundingRateResult(symbol="XRP", rate_per_8h_pct=rate, raw_rate=0.0, raw_unit="u",
                                                source="s", mark_price=mark, rate_per_8h_pct_next=nxt)

    first, second, third, fourth = funding._SOURCE_NAMES
    monkeypatch.setattr(funding, first, source(float("nan")))            # Deribit and BitMEX parse "nan" as a float
    monkeypatch.setattr(funding, second, source(float("inf")))
    monkeypatch.setattr(funding, third, source(0.01, mark=float("inf"), nxt=float("nan")))
    monkeypatch.setattr(funding, fourth, source(0.5))
    got = funding.fetch_funding_rate("XRP")
    assert (got.rate_per_8h_pct, got.mark_price, got.rate_per_8h_pct_next) == (0.01, None, None)
    monkeypatch.setattr(funding, third, source(0.02, mark=1.5, nxt=0.03))
    assert funding.fetch_funding_rate("XRP") == source(0.02, mark=1.5, nxt=0.03)("XRP")
    monkeypatch.setattr(funding, third, source(float("-inf")))
    assert funding.fetch_funding_rate("XRP").rate_per_8h_pct == 0.5


def test_a_funding_source_that_blows_up_is_skipped(monkeypatch) -> None:
    from memecheck.common import funding

    def explode(symbol):
        raise RuntimeError("an answer in a shape nobody planned for")

    names = list(funding._SOURCE_NAMES)
    assert names, "no funding source configured"
    for name in names:
        monkeypatch.setattr(funding, name, explode)
    assert funding.fetch_funding_rate("XRP") is None
    assert funding.fetch_funding_rate("") is None and funding.fetch_funding_rate("  ") is None


def exchange_source(monkeypatch, answers: list[object]):
    from memecheck.monitor import cex_source

    served = iter(answers)
    monkeypatch.setattr(cex_source, "fetch_cex_ticker", lambda symbol: next(served))
    errors: list[str] = []
    return cex_source.CexPerpPollSource("XRP", interval_seconds=0.0001, on_error=errors.append), errors


def test_an_exchange_poll_that_blows_up_is_a_failed_poll(monkeypatch) -> None:
    src, errors = exchange_source(monkeypatch, [{"symbol": "PF_XRPUSD", "markPrice": 1.0}])

    def explode():
        raise RuntimeError("anything at all")

    monkeypatch.setattr(src, "_poll", explode)
    assert src._poll_once() is None
    assert errors == ["poll error: unexpected answer (RuntimeError)"]


def test_exchange_figures_that_are_not_numbers_are_left_out(monkeypatch) -> None:
    src, errors = exchange_source(monkeypatch, [{"symbol": "PF_XRPUSD", "markPrice": 1.0}])
    nan = float("nan")
    odd = {"symbol": "PF_XRPUSD", "markPrice": 2.0, "indexPrice": nan, "fundingRate": 10 ** 400,
           "fundingRatePrediction": "1e999", "vol24h": float("inf"), "openInterest": True, "bid": "x", "ask": [1],
           "change24h": {}}
    ev = src._event_from_ticker(odd)
    assert ev.mark == 2.0
    assert (ev.index, ev.basis_pct, ev.spread_bps, ev.change_24h_pct) == (None,) * 4
    # read as 0.7.2 read them: an infinite volume is shown as a very large one, `true` is 1
    assert (ev.vol_24h_usd, ev.open_interest_usd) == (1e15, 2.0)
    # The funding rate is compared with a threshold, so a rate too large to hold is a huge
    # rate, as `cex-check` reads it and as 0.7.2 alerted on it. Not-a-number is still no rate.
    assert ev.funding_per_8h_pct == ev.funding_next_pct == 1e15  # capped after conversion
    quiet = src._event_from_ticker({**odd, "fundingRate": nan, "fundingRatePrediction": "x"})
    assert (quiet.funding_per_8h_pct, quiet.funding_next_pct) == (None, None)
    # no mark price, or one that is zero, below zero, text or not-a-number: the poll gave no reading
    for bad_mark in (nan, 0, -1, "x", None, False, float("-inf"), "-1e999", [], {}):
        assert src._event_from_ticker({"symbol": "PF_XRPUSD", "markPrice": bad_mark}) is None, bad_mark
    assert errors == ["poll error: missing or zero mark price"] * 10
    # `true` and a price beyond any float are read as `cex-check` reads them and as 0.7.2 did
    # (1, and infinite), because the alert 0.7.2 raised on them must not be lost
    one = src._event_from_ticker({**odd, "markPrice": True, "indexPrice": 2.0})
    assert (one.mark, one.basis_pct) == (1.0, -50.0)
    for huge in (float("inf"), "1e999", 10 ** 400):
        beyond = src._event_from_ticker({"symbol": "PF_XRPUSD", "markPrice": huge, "indexPrice": 2.0,
                                         "fundingRate": 0.01, "openInterest": 5.0, "vol24h": 0, "bid": 1, "ask": 2})
        assert (beyond.mark, beyond.basis_pct) == (1e15, 1e15), huge          # shown within bounds
        assert (beyond.funding_per_8h_pct, beyond.spread_bps) == (0.0, 0.0)
        assert beyond.open_interest_usd == float("inf") and beyond.vol_24h_usd is None    # 0 times infinity
        assert cex_decision([beyond]).kind == "basis_premium"


def as_0_7_2_read_the_ticker(ticker: dict) -> Optional[CexPerpEvent]:
    """The figures 0.7.2's `_event_from_ticker` made of a ticker, its arithmetic copied."""
    def f(x):
        try:
            return float(x) if x is not None else None
        except (TypeError, ValueError):
            return None

    mark, index, oi = f(ticker.get("markPrice")), f(ticker.get("indexPrice")), f(ticker.get("openInterest"))
    rate = f(ticker.get("fundingRate"))
    if mark is None or mark <= 0:
        return None                                  # "poll error: missing or zero mark price"
    return CexPerpEvent(
        ts=0.0, symbol="XRP", mark=mark, index=index,
        funding_per_8h_pct=(rate / mark) * 8 * 100 if rate is not None else None, funding_next_pct=None,
        basis_pct=((mark - index) / index * 100) if (index is not None and index > 0) else None,
        vol_24h_usd=None, open_interest_usd=oi * mark if oi is not None else None, spread_bps=None,
        change_24h_pct=None,
    )


ODD_FIGURES = (True, False, "1e999", "-1e999", float("inf"), float("-inf"), float("nan"), "x", None, 0, -5.0,
               1e300, 1e308, 9e14, 2e15, 5.0, 40_000.0, 100_000.0)


@pytest.mark.parametrize("field", ["markPrice", "indexPrice", "openInterest", "fundingRate"])
def test_cex_watch_alerts_on_every_odd_figure_0_7_2_alerted_on(monkeypatch, field) -> None:
    """The fourth review: an index of `true` and an open interest of true, false or 1e999
    no longer alerted, because these figures were read as "not a number". Every odd value,
    on the first reading or the second, now against what 0.7.2 made of the same two tickers."""
    normal = {"symbol": "PF_XRPUSD", "markPrice": 2.0, "indexPrice": 2.0, "openInterest": 50_000.0,
              "fundingRate": 0.0}
    src, _errors = exchange_source(monkeypatch, [normal])
    compared = alerted = 0

    def readings(read, tickers) -> list:
        """What a version's rules see: a poll without a usable mark price is skipped by both."""
        events = [read(t) for t in tickers]
        return [ev for ev in events if ev is not None and ev.mark is not None and ev.mark > 0]

    for first in ODD_FIGURES + ("normal",):
        for second in ODD_FIGURES + ("normal",):
            tickers = [normal if value == "normal" else {**normal, field: value} for value in (first, second)]
            old = cex_decision(readings(as_0_7_2_read_the_ticker, tickers))
            new = cex_decision(readings(src._event_from_ticker, tickers))
            compared += 1
            if old.action == ACTION_ALERT:
                alerted += 1
                assert new.action == ACTION_ALERT, (field, first, second, old.reason)
                assert set((old.kind or "").split("+")) <= set((new.kind or "").split("+")), (field, first, second)
    assert compared == 361 and alerted > 0


def test_an_open_interest_beyond_any_market_is_divided_as_it_is_and_shown_within_bounds(monkeypatch) -> None:
    normal = {"symbol": "PF_XRPUSD", "markPrice": 2.0, "indexPrice": 2.0, "openInterest": 50_000.0}
    src, _errors = exchange_source(monkeypatch, [normal])
    first, then = src._event_from_ticker({**normal, "openInterest": "1e999"}), src._event_from_ticker(normal)
    assert first.open_interest_usd == float("inf")
    # from an infinite first reading everything after is a fall of 100%: an alert, as it was
    fall = cex_decision([first, then])
    assert fall.action == ACTION_ALERT and fall.kind == "oi_drop" and fall.metrics["oi_delta_pct"] == -100.0
    # also when the later figure is very large itself (held to 1e15 first, the two would differ by 10%)
    assert cex_decision([first, src._event_from_ticker({**normal, "openInterest": 4.5e14})]).kind == "oi_drop"
    # infinity after infinity is no change that can be worked out: no alert, as it was, and no figure
    same = cex_decision([first, first])
    assert same.action == ACTION_NONE and same.metrics["oi_delta_pct"] is None
    # what is shown and logged is a number
    assert fall.metrics["open_interest_usd"] == 100_000.0 and same.metrics["open_interest_usd"] == 1e15
    down = cex_decision([then, src._event_from_ticker({**normal, "openInterest": "-1e999"})])
    assert down.action == ACTION_ALERT and down.metrics["oi_delta_pct"] == -1e15
    assert "open interest dropped -1000000000000000% vs baseline" in down.reason
    assert cex_runner._ce_to_le(first).liquidity_usd == 1e15


# ----------------------------- the limit on polls ---------------------------


def test_max_ticks_ends_the_run_on_a_reading_that_follows_failed_polls() -> None:
    items = [gap(0.0, 1, since=None), gap(5.0, 2, since=None)] + [reading(10.0 + 5 * i, 1000.0) for i in range(4)]
    stats = asyncio.run(run_monitor(Scripted(items), max_ticks=3, print_each_tick=False))
    assert (stats.ticks, stats.gaps) == (1, 2) and stats.last_event.ts == 10.0
    cex_items = [gap(0.0, 1, since=None), gap(30.0, 2, since=None)] + [perp(60.0 + 30 * i) for i in range(4)]
    cex = asyncio.run(cex_runner.run_cex_monitor(Scripted(cex_items), max_ticks=3, print_each_tick=False))
    assert (cex.ticks, cex.gaps) == (1, 2) and cex.last_event.ts == 60.0
    unlimited = asyncio.run(run_monitor(Scripted(items), print_each_tick=False))
    assert (unlimited.ticks, unlimited.gaps) == (4, 2)


def test_the_watch_command_uses_a_buffer_sized_for_its_interval(monkeypatch) -> None:
    seen = {}

    async def fake_run_monitor(source, **kwargs):
        seen.update(kwargs)
        return runner_mod.RunStats()

    for name in ("MEMECHECK_TELEGRAM_TOKEN", "MEMECHECK_DISCORD_WEBHOOK", "MEMECHECK_NTFY_TOPIC"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runner_mod, "DexScreenerPollSource", OneReading)
    monkeypatch.setattr(runner_mod, "run_monitor", fake_run_monitor)
    assert runner_mod.run_watch_cli("0xtoken", forced_chain=None, interval=0.25, max_ticks=1, audit_enabled=False) == 0
    assert seen["state"].buffer_size == state_for_interval(0.25).buffer_size > 2800
    assert seen["max_ticks"] == 1 and seen["alert_repeat_seconds"] == 300.0


# ----------------------------- an exchange alert that comes back ------------


def test_an_exchange_alert_that_went_away_and_came_back_is_sent_again() -> None:
    """The gate has to be shown the quiet readings too; otherwise it cannot know the
    alert ever went away, and the second occurrence would wait out the repeat time."""
    hot = EXTREME_FUNDING_PER_8H_PCT * 2
    events = ([perp(0.0, funding=hot)] + [perp(30.0 * i) for i in (1, 2, 3)]
              + [perp(120.0, funding=hot), perp(150.0, funding=hot)])
    channel = Recording()
    stats = asyncio.run(cex_runner.run_cex_monitor(Scripted(events), alerts=AlertDispatcher([channel]),
                                                   print_each_tick=False, alert_repeat_seconds=3600.0))
    assert [k for _a, k, _t in channel.sent] == ["funding_extreme", "funding_extreme"]
    assert (stats.alerts_fired, stats.messages_sent) == (3, 2)


def test_a_failed_exchange_push_is_tried_again() -> None:
    hot = EXTREME_FUNDING_PER_8H_PCT * 2
    bad = Failing(fail_first=1)
    stats = asyncio.run(cex_runner.run_cex_monitor(Scripted([perp(30.0 * i, funding=hot) for i in range(4)]),
                                                   alerts=AlertDispatcher([bad]), print_each_tick=False))
    assert bad.attempts == 2 and bad.delivered == [(ACTION_ALERT, "funding_extreme")]
    assert (stats.messages_sent, stats.retries) == (1, 1)


def test_the_summary_of_a_run_counts_the_retries(monkeypatch, tmp_path: Path, capsys) -> None:
    class UnderTheFloor(OneReading):
        async def stream(self):
            for ev in under_the_floor_tape()[:14]:
                yield ev

    class FailsTwice(Failing):
        name = "telegram"

        def __init__(self) -> None:
            super().__init__(fail_first=2)

    for name in ("MEMECHECK_TELEGRAM_TOKEN", "MEMECHECK_DISCORD_WEBHOOK", "MEMECHECK_NTFY_TOPIC"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runner_mod, "DexScreenerPollSource", UnderTheFloor)
    monkeypatch.setattr(runner_mod.AlertDispatcher, "from_env",
                        classmethod(lambda cls, include_console=True: ImmediateDispatcher([Recording(), FailsTwice()])))
    assert runner_mod.run_watch_cli("0xtoken", forced_chain=None, interval=5.0, max_ticks=14, audit_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "1 message(s) sent, 2 further tries on a channel that had failed." in err
    (log,) = list(tmp_path.iterdir())
    stop = audit_records(log)[-1]
    assert (stop["kind"], stop["messages_sent"], stop["retries"]) == ("stop", 1, 2)
    # a run without a failed push says nothing about retries
    monkeypatch.setattr(runner_mod.AlertDispatcher, "from_env",
                        classmethod(lambda cls, include_console=True: cls([Recording()])))
    assert runner_mod.run_watch_cli("0xtoken", forced_chain=None, interval=5.0, max_ticks=14, audit_enabled=False) == 0
    quiet = capsys.readouterr().err
    assert "1 message(s) sent." in quiet and "further tr" not in quiet


def test_an_all_clear_that_a_channel_fails_to_deliver_is_not_sent_again() -> None:
    """The all-clear is news, not an alarm: missing it leaves the reader believing the
    watch is blind, which is the careful side to err on."""
    flaky = Failing(fail_first=10 ** 9)
    good = Recording()
    items = ([reading(0.0, 1000.0)] + [gap(5.0 * n, n) for n in (1, 2, 3)]
             + [reading(20.0 + 5 * i, 1000.0) for i in range(8)])
    stats = asyncio.run(run_monitor(Scripted(items), decider=Decider(), alerts=AlertDispatcher([good, flaky]),
                                    print_each_tick=False))
    assert [k for _a, k, _t in good.sent] == [KIND_SOURCE_GAP, KIND_SOURCE_RESUMED]
    # the gap alert: one try with the others; its one retry would need the alert to still hold, and readings came back
    assert flaky.attempts == 2 and (stats.messages_sent, stats.retries) == (2, 0)


def test_the_poller_does_not_take_reserves_it_is_handed_on_trust(monkeypatch) -> None:
    """Whatever derives the reserves, the reserves of a reading are finite figures that are not
    negative. Where they are not, the reading has no reserves (and so no invariant), and its
    liquidity is the figure worked out as 0.7.2 worked it out; without one it is no reading."""
    for junk in ((float("nan"), 10.0, 100.0), (2000.0, float("inf"), 100.0), (2000.0, 10.0, float("nan")),
                 (-2000.0, 10.0, 100.0), (2000.0, -10.0, 100.0), (2000.0, 10.0, -100.0), (2000.0, 1e200, 1e200)):
        monkeypatch.setattr(source_mod, "derive_reserves", lambda pair, junk=junk: junk)
        ev = _event_from_pair(ds_pair(), POOL)
        assert (ev.liquidity_usd, ev.base_reserve, ev.quote_reserve, ev.quote_price_usd) == (2000.0, 0.0, 0.0, 0.0), junk
        assert _event_from_pair(ds_pair(priceUsd="1e999"), POOL) is None, junk       # no finite figure either way
    monkeypatch.setattr(source_mod, "derive_reserves", lambda pair: (2000.0, 10.0, 100.0))
    ev = _event_from_pair(ds_pair(), POOL)
    assert (ev.liquidity_usd, ev.base_reserve, ev.quote_reserve) == (2000.0, 2000.0, 10.0)


def test_an_all_clear_no_channel_delivered_leaves_no_debt_in_the_gate() -> None:
    from memecheck.monitor.action.alert import AlertSender

    stats = runner_mod.RunStats()
    sender = AlertSender(AlertDispatcher([Failing(fail_first=10 ** 9)]), stats=stats, header="T/USDC")
    resumed = decide_resumed(3, 15.0)
    asyncio.run(sender.notice(resumed, reading(0.0, 1000.0), 1))
    assert sender.gate.owed(resumed) == [] and (stats.messages_sent, stats.retries) == (1, 0)
    # an alert is another matter: the channel that failed owes it
    floor = Decision(ACTION_EXECUTE, "r", {}, KIND_CRITICAL_FLOOR)
    asyncio.run(sender.offer(floor, reading(0.0, 1000.0), 0.0, 1))
    assert sender.gate.owed(floor) == ["failing"]
    # and with no channels at all nothing is sent and nothing breaks
    silent = AlertSender(None, stats=runner_mod.RunStats())
    asyncio.run(silent.notice(resumed, reading(0.0, 1000.0), 1))
    assert asyncio.run(silent.offer(floor, reading(0.0, 1000.0), 0.0, 1)) is None


def test_a_funding_rate_too_large_to_hold_still_alerts_in_cex_watch(monkeypatch) -> None:
    src, _errors = exchange_source(monkeypatch, [{"symbol": "PF_XRPUSD", "markPrice": 1.0}])
    for huge in ("1e999", float("inf"), 10 ** 400, True):
        ev = src._event_from_ticker({"symbol": "PF_XRPUSD", "markPrice": 1.0, "indexPrice": 1.0, "fundingRate": huge})
        decision = cex_decision([ev])
        assert (decision.action, "funding_extreme" in (decision.kind or "")) == (ACTION_ALERT, True), huge
        assert len(decision.reason) < 300


def test_a_pool_whose_token_blocks_are_not_objects_can_still_be_watched(monkeypatch) -> None:
    primary = {"chainId": "solana", "pairAddress": "P", "baseToken": "TOK", "quoteToken": 5, "dexId": "raydium"}
    monkeypatch.setattr(source_mod, "fetch_dex_pairs", lambda a, c=None: (primary, [primary], None))
    pool = source_mod._resolve_pool("X", None)
    assert (pool.chain, pool.pair_address, pool.base_symbol, pool.quote_symbol) == ("solana", "P", None, None)


@pytest.mark.parametrize("exchange,missing", [(False, False), (False, True), (True, False)])
def test_intermittent_readings_do_not_clear_a_gap_alert(exchange, missing) -> None:
    channel = Recording()
    items = []
    failed = 0
    for i, poll in enumerate("FFFRRFFRFFFRRRFFF"):
        ts = 5.0 * i
        if poll == "F":
            failed += 1
            items.append(gap(ts, failed, missing=missing))
        else:
            failed = 0
            items.append(perp(ts) if exchange else reading(ts, 1000.0))
    run = cex_runner.run_cex_monitor if exchange else run_monitor
    asyncio.run(run(Scripted(items), alerts=AlertDispatcher([channel]), print_each_tick=False))
    kind = KIND_POOL_MISSING if missing else KIND_SOURCE_GAP
    assert [k for _, k, _ in channel.sent] == [kind, KIND_SOURCE_RESUMED, kind]


def test_a_slow_retry_does_not_delay_the_next_poll_or_start_another_retry() -> None:
    async def check():
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        class SlowRetry(AlertDispatcher):
            async def dispatch(self, decision, event, header, only=None):
                calls.append(only)
                if only:
                    started.set()
                    await release.wait()
                return [DispatchResult("test", False, "offline")]

        class Polls(LiquiditySource):
            async def stream(self):
                for ev in under_the_floor_tape()[:12]:
                    yield ev
                await started.wait()
                yield reading(80.0, 400.0)
                release.set()

        stats = await run_monitor(Polls(), decider=Decider(), alerts=SlowRetry([]), print_each_tick=False)
        assert calls == [None, ["test"]] and stats.retries == 1

    asyncio.run(asyncio.wait_for(check(), 1.0))


def test_large_mark_does_not_mask_extreme_funding(monkeypatch) -> None:
    from memecheck.common.cex_health import analyze_cex_perp

    ticker = {"symbol": "PF_XRPUSD", "markPrice": 1e24, "fundingRate": 1e20}
    src, _ = exchange_source(monkeypatch, [ticker])
    event = src._event_from_ticker(ticker)
    assert event.funding_per_8h_pct == pytest.approx(0.08)
    assert analyze_cex_perp(ticker)[2]["funding_per_8h_pct"] == event.funding_per_8h_pct
    assert cex_decision([event]).action == ACTION_ALERT


def test_exchange_retries_are_on_every_poll_and_stop_once_delivered() -> None:
    class Timed(Failing):
        def __init__(self):
            super().__init__(fail_first=3)
            self.times = []

        def send_sync(self, decision, event, header):
            self.times.append(event.ts)
            return super().send_sync(decision, event, header)

    failing = Timed()
    healthy = Recording()
    times = (0, 1, 4.9, 5.1, 10, 15, 15.2, 35, 35.3, 70, 299, 300)
    events = [perp(t, funding=0.2) for t in times]
    stats = asyncio.run(cex_runner.run_cex_monitor(
        Scripted(events), alerts=ImmediateDispatcher([healthy, failing]), print_each_tick=False,
    ))
    # the first send and a retry on each of the next three polls; it has it then, and
    # hears nothing more until the regular repeat five minutes after the first send
    assert failing.times == [0, 1, 4.9, 5.1, 300]
    assert len(healthy.sent) == 2 and (stats.messages_sent, stats.retries) == (2, 3)


@pytest.mark.parametrize("seen_by", ["the next poll", "the end of the run"])
def test_an_error_inside_a_background_retry_is_not_swallowed(seen_by) -> None:
    """A retry runs beside the polling. If it breaks (here: the log cannot be written),
    the watch must end with that error, as it did when every send was waited for, and
    not carry on with a log that is no longer being written."""
    class BrokenLog:
        def write(self, kind: str, payload: dict) -> None:
            if "retry_for" in payload:
                raise OSError("disk full")

    class Counts:
        messages_sent = retries = 0

    async def check() -> None:
        sender = alert_mod.AlertSender(ImmediateDispatcher([Failing(fail_first=10 ** 9)]), stats=Counts(),
                                       audit=BrokenLog())
        floor = Decision(ACTION_EXECUTE, "r", {}, KIND_CRITICAL_FLOOR)
        await sender.offer(floor, reading(0.0, 400.0), 0.0, 1)          # the full send: failed, so it is owed
        await sender.offer(floor, reading(5.0, 400.0), 5.0, 2)          # the retry, in the background, breaks
        with pytest.raises(OSError, match="disk full"):
            if seen_by == "the next poll":
                await sender.offer(floor, reading(10.0, 400.0), 10.0, 3)
            else:
                await sender.finish()

    asyncio.run(check())


def test_a_late_retry_cannot_reopen_a_cleared_outage_or_overwrite_a_new_one() -> None:
    gate = AlertGate()
    blind = Decision(ACTION_ALERT, "r", {}, KIND_SOURCE_GAP)
    assert gate.take_retry(blind) is None                        # nothing is owed yet
    assert gate.should_send(blind, 0)
    gate.delivered(blind, [DispatchResult("bad", False, "")])
    old = gate.take_retry(blind)
    assert old is not None and old.channels == ["bad"]
    assert gate.take_retry(blind) is None                        # one retry per alert is on its way at a time
    gate.forget(ACTION_ALERT, KIND_SOURCE_GAP)
    gate.delivered(blind, [DispatchResult("bad", False, "")], old)
    assert not gate.owed(blind)
    assert gate.should_send(blind, 10)
    gate.delivered(blind, [DispatchResult("new", False, "")])
    gate.delivered(blind, [DispatchResult("bad", True, "")], old)
    assert gate.owed(blind) == ["new"]
    # a retry that failed leaves the debt, and the next poll may start another
    new = gate.take_retry(blind)
    gate.delivered(blind, [DispatchResult("new", False, "")], new)
    assert gate.owed(blind) == ["new"] and gate.take_retry(blind) is not None
    # with no repeat time every alert tick is a full send, so nothing is ever owed
    every_tick = AlertGate(repeat_seconds=0)
    every_tick.delivered(blind, [DispatchResult("bad", False, "")])
    assert every_tick.owed(blind) == [] and every_tick.take_retry(blind) is None


# ----------------------------- lines the fifth review found no test watching --


def test_the_audit_log_is_json_whatever_is_written_to_it(tmp_path: Path) -> None:
    """Every record goes through the same cleaning as `--json`: a figure that is not finite is
    null, and a label nested past any use is cut. `json.dumps` would write `Infinity`, and
    would give up on the nesting."""
    deep: list = []
    for _ in range(3_000):
        deep = [deep]
    audit = AuditLogger(tmp_path / "run.jsonl")
    audit.write("start", {"dex": deep, "liq": float("inf"), "px": float("nan"), "ok": 1.5})
    audit.write("tick", {"metrics": {"delta": float("-inf")}})
    audit.close()

    def not_json(name: str) -> None:
        raise AssertionError(f"{name} in the audit log")

    lines = (tmp_path / "run.jsonl").read_text(encoding="utf-8").splitlines()
    first, second = (json.loads(line, parse_constant=not_json) for line in lines)
    assert (first["liq"], first["px"], first["ok"], second["metrics"]["delta"]) == (None, None, 1.5, None)
    assert "nested too deeply" in lines[0]


def test_the_exchange_tick_row_never_prints_inf(capsys) -> None:
    """The open interest is kept unclamped for the rule that divides it. What is printed is not."""
    event = dataclasses.replace(perp(0.0), open_interest_usd=float("inf"), vol_24h_usd=1e15)
    cex_runner._print_cex_tick(1, event, cex_decision([event]))
    row = capsys.readouterr().out
    assert "inf" not in row.lower() and "nan" not in row.lower() and "$" in row


def test_a_retry_that_ends_after_its_alert_was_forgotten_leaves_no_debt() -> None:
    """The sender has to hand the gate the retry a result belongs to. Without it a retry that
    fails after the alert went away (or after the all-clear) writes a fresh debt, and the next
    poll sends a retry for an alert that no longer holds."""
    async def check() -> None:
        release = asyncio.Event()
        sends: list = []

        class Hanging(AlertDispatcher):
            async def dispatch(self, decision, event, header, only=None):
                sends.append(only)
                if only:
                    await release.wait()            # the retry hangs until it is let go
                return [DispatchResult("push", False, "offline")]

        class Counts:
            messages_sent = retries = 0

        sender = alert_mod.AlertSender(Hanging([]), stats=Counts())
        blind = Decision(ACTION_ALERT, "r", {}, KIND_SOURCE_GAP)
        await sender.offer(blind, reading(0.0, 1000.0), 0.0, 1)             # sent, failed: owed
        await sender.offer(blind, reading(5.0, 1000.0), 5.0, 2)             # the retry starts and hangs
        assert sends == [None, ["push"]] and sender.gate.owed(blind) == ["push"]
        sender.gate.forget(ACTION_ALERT, KIND_SOURCE_GAP)                    # the all-clear
        release.set()
        await sender.finish()                                               # the late retry comes back, failed
        assert sender.gate.owed(blind) == [] and sender.gate.take_retry(blind) is None

    asyncio.run(asyncio.wait_for(check(), 2.0))
