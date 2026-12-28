"""Decision engine — stateful, with debounce.

The engine reads a `MonitorState`, computes the three rule conditions, and
returns a `Decision`. It carries small private state (consecutive-tick
counters) so debounce is enforced WITHIN the engine, not by the runner.

Rules (defaults overridable via DecisionConfig):

  CRITICAL FLOOR
    L_t / L_0 < CRITICAL_LIQ_RATIO  (default 0.5)
    → EXECUTE immediately, no debounce.
    Rationale: half the liquidity is gone since you started watching; whether
    by atomic pull or fast bleed, sit-and-wait is not an option.

  LARGE SINGLE EVENT
    ΔL_10s ≤ -LARGE_EVENT_PCT  (default -20%)
    → EXECUTE after LARGE_EVENT_DEBOUNCE consecutive ticks (default 2).
    Rationale: a single 20% drop in 10 seconds is almost certainly real
    distribution or a partial pull. Two consecutive ticks of -20% removes
    false positives from one bad polled sample.
    The second tick sees the drop only if it comes less than 10 seconds after
    the first, so the rule needs a polling interval under 10 seconds.

  SLOW BLEED
    ΔL_60s ≤ -SLOW_BLEED_60S_PCT  (default -10%)  AND
    ΔL_300s ≤ -SLOW_BLEED_300S_PCT  (default -15%)
    → ALERT immediately on first hit; escalate to EXECUTE after
      SLOW_BLEED_DEBOUNCE consecutive ticks (default 6, ≈ 30s at 5s polling).
    Rationale: liquidity decaying steadily over minutes is the classic soft
    rug. Alert first to give the human a chance to react; escalate if it
    keeps bleeding.

  Otherwise → NONE (no action). The decision metrics still report the
  observed windowed deltas for audit and console display.

If multiple rules fire on the same tick, the most severe wins:
  EXECUTE > ALERT > NONE

What "liquidity" is here: twice the quote-side reserve, in dollars. That is
what can be taken out of the pool by selling, and it falls for two different
reasons: someone withdraws liquidity, or the price falls (in a constant-
product pool the quote side shrinks with the square root of the price, so a
75% sell-off halves it with nobody withdrawing anything). The metrics carry
the pool's invariant √(base × quote) and the price, both against the start,
so an alert shows which of the two it is.

The source can also fail to give a reading at all. `decide_gap` turns that
into an ALERT: a monitor that cannot see the pool must say so.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Optional

from memecheck.monitor.state import MonitorState


ACTION_NONE: str = "NONE"
ACTION_ALERT: str = "ALERT"
ACTION_EXECUTE: str = "EXECUTE"

# Severity ordering for "most severe wins" logic.
_SEVERITY: dict[str, int] = {ACTION_NONE: 0, ACTION_ALERT: 1, ACTION_EXECUTE: 2}


# Which rule a decision comes from. The alert gate uses it to tell "the same alert,
# still true" from "a different alert"; the reason text changes on every tick.
KIND_CRITICAL_FLOOR: str = "critical_floor"
KIND_LARGE_EVENT: str = "large_event"
KIND_SLOW_BLEED: str = "slow_bleed"
KIND_SOURCE_GAP: str = "source_gap"
KIND_POOL_MISSING: str = "pool_missing"
KIND_SOURCE_RESUMED: str = "source_resumed"
KIND_EMPTY_BASELINE: str = "empty_baseline"
KIND_BASELINE_TAKEN: str = "baseline_taken"

# Failed polls in a row before the monitor says it is blind.
GAP_ALERT_AFTER: int = 3

# Readings in a row, after a "no reading" alert, before the all-clear is given.
RESUME_AFTER: int = 3

# Decisions that are news and not alarms. They travel as alerts, so that every
# channel carries them, under a label of their own.
NOTICE_LABELS: dict[str, str] = {
    KIND_SOURCE_RESUMED: "RESUMED",
    KIND_BASELINE_TAKEN: "WATCHING",
}


@dataclass(frozen=True)
class Decision:
    action: str
    reason: Optional[str] = None
    metrics: dict[str, Any] = field(default_factory=dict)
    kind: Optional[str] = None

    @property
    def severity(self) -> int:
        return _SEVERITY.get(self.action, 0)


@dataclass(frozen=True)
class DecisionConfig:
    """All thresholds for the decision engine, overridable at construction.

    Hand-set defaults; nothing in this repository validates them against
    real liquidity pulls (see "Measured performance" in the README). Override
    individual fields via `DecisionConfig(critical_liq_ratio=0.4, ...)`.
    """

    # Critical floor — liquidity vs starting baseline.
    critical_liq_ratio: float = 0.5

    # Large single event — 10-second window.
    large_event_pct: float = -20.0           # ΔL_10s ≤ this triggers
    large_event_debounce: int = 2            # required consecutive ticks

    # Slow bleed — 60s AND 300s windows both bad.
    slow_bleed_60s_pct: float = -10.0
    slow_bleed_300s_pct: float = -15.0
    slow_bleed_debounce: int = 6             # ticks to escalate ALERT → EXECUTE


DEFAULT_CONFIG: DecisionConfig = DecisionConfig()


def decide_noop(state: MonitorState) -> Decision:
    """Placeholder kept for tests / dry-run mode. Always NONE.

    Useful for verifying that the source + state + runner pipeline behaves
    correctly without ever firing an action. Reports the same metrics shape
    as the real Decider so audit log entries are uniform.
    """
    return Decision(
        action=ACTION_NONE,
        reason=None,
        metrics=_metrics_snapshot(state),
    )


def _metrics_snapshot(state: MonitorState) -> dict[str, Any]:
    m: dict[str, Any] = {"count": state.count}
    cur = state.current
    if cur is not None:
        m["liquidity_usd"] = cur.liquidity_usd
        m["price_usd"] = cur.price_usd
    m["delta_vs_baseline_pct"] = state.liquidity_vs_baseline_pct()
    m["delta_10s_pct"] = state.windowed_delta_pct(10)
    m["delta_60s_pct"] = state.windowed_delta_pct(60)
    m["delta_300s_pct"] = state.windowed_delta_pct(300)
    # Why the depth moved: the pool's invariant falls only when liquidity is taken
    # out; the price falls when people sell. None on tapes, which carry no reserves.
    base = state.baseline
    m["invariant_vs_baseline_pct"] = None
    m["price_vs_baseline_pct"] = None
    if cur is not None and base is not None:
        k0 = base.base_reserve * base.quote_reserve
        k1 = cur.base_reserve * cur.quote_reserve
        if k0 > 0 and k1 >= 0:
            m["invariant_vs_baseline_pct"] = (math.sqrt(k1 / k0) - 1.0) * 100.0
        if base.price_usd > 0:
            m["price_vs_baseline_pct"] = (cur.price_usd / base.price_usd - 1.0) * 100.0
    return m


def decide_resumed(
    failed_polls: int, blind_seconds: Optional[float] = None, stretches: int = 1
) -> Decision:
    """The message that ends a "no reading" alert: the source is answering again.

    `stretches` is the number of separate runs of failed polls the alert covered;
    with more than one, `failed_polls` is their total.
    """
    if stretches > 1:
        reason = f"Readings resumed after {failed_polls} failed polls in {stretches} stretches."
    else:
        lasted = f" ({blind_seconds:.0f}s without a reading)" if blind_seconds is not None else ""
        reason = f"Readings resumed after {failed_polls} failed polls in a row{lasted}."
    return Decision(
        action=ACTION_ALERT,
        reason=reason,
        metrics={"failed_polls": failed_polls, "stretches": stretches, "seconds_blind": blind_seconds},
        kind=KIND_SOURCE_RESUMED,
    )


def decide_baseline_taken(liquidity_usd: float) -> Decision:
    """The message that ends an "empty when watching started" alert."""
    return Decision(
        action=ACTION_ALERT,
        reason="Liquidity has arrived. The rules measure from this reading on.",
        metrics={"liquidity_usd": liquidity_usd},
        kind=KIND_BASELINE_TAKEN,
    )


class GapEpisode:
    """Follows a stretch of blindness from its alert to its all-clear.

    Call `failed_poll` for every poll that gave no reading and `reading` for every
    reading. Once a failed poll has raised the "no reading" alert, the all-clear is
    due when `resume_after` readings have arrived in a row. So a source that
    answers once between failures is one standing alert, not an alert and an
    all-clear on every cycle, and "readings resumed" is never the last word about
    a source that has started failing again.
    """

    def __init__(self, resume_after: int = RESUME_AFTER) -> None:
        self._resume_after = max(1, resume_after)
        self._open = False                      # alerted, and no all-clear given yet
        self._current = 0                       # failed polls in the run now going on
        self._failed = 0                        # failed polls in the runs that have ended
        self._stretches = 0                     # how many runs those were
        self._blind_seconds: Optional[float] = None
        self._readings = 0                      # readings in a row since the last failed poll

    @property
    def open(self) -> bool:
        return self._open

    def failed_poll(
        self, consecutive_failures: int, seconds_since_last_reading: Optional[float], alerted: bool
    ) -> None:
        self._readings = 0
        self._current = consecutive_failures
        if alerted:
            self._open = True
        if self._open:
            self._blind_seconds = seconds_since_last_reading

    def reading(self) -> Optional[Decision]:
        """Returns the all-clear on the reading that makes it due, else None."""
        if not self._open:
            return None                         # no alert was raised, so there is nothing to end
        if self._current:
            self._failed += self._current
            self._stretches += 1
            self._current = 0
        self._readings += 1
        if self._readings < self._resume_after:
            return None
        resumed = decide_resumed(self._failed, self._blind_seconds, self._stretches)
        self._open = False
        self._failed = self._stretches = self._readings = 0
        self._blind_seconds = None
        return resumed


def decide_gap(
    consecutive_failures: int,
    error: str,
    *,
    seconds_since_last_reading: Optional[float] = None,
    pool_missing: bool = False,
    alert_after: int = GAP_ALERT_AFTER,
    what: str = "pool",
) -> Decision:
    """What to do about a poll that gave no reading.

    `what` names the thing being watched in the alert text ("pool" for `watch`,
    "contract" for `cex-watch`).

    One failed poll is noise. From `alert_after` failures in a row the monitor is
    blind and raises an ALERT (not EXECUTE: nothing is known about the pool, in
    either direction). A source that answers but no longer lists the pool is
    reported as such, since a delisted or migrated pool looks exactly like that.
    """
    metrics: dict[str, Any] = {
        "consecutive_failures": consecutive_failures,
        "seconds_since_last_reading": seconds_since_last_reading,
        "error": error,
        "stale": True,
    }
    if consecutive_failures < alert_after:
        return Decision(action=ACTION_NONE, reason=None, metrics=metrics)
    blind_for = (
        f" (last reading {seconds_since_last_reading:.0f}s ago)"
        if seconds_since_last_reading is not None else " (no reading yet)"
    )
    if pool_missing:
        return Decision(
            action=ACTION_ALERT,
            reason=(
                f"The source no longer lists this pool: {consecutive_failures} polls "
                f"in a row{blind_for}. It may be drained, delisted or migrated. "
                f"The {what} is NOT being watched."
            ),
            metrics=metrics,
            kind=KIND_POOL_MISSING,
        )
    return Decision(
        action=ACTION_ALERT,
        reason=(
            f"No reading for {consecutive_failures} polls in a row{blind_for}: {error}. "
            f"The {what} is NOT being watched."
        ),
        metrics=metrics,
        kind=KIND_SOURCE_GAP,
    )


class Decider:
    """Stateful decision engine with per-rule debounce counters.

    Construct one per monitored token and call `decide(state)` once per
    tick. The instance tracks how many consecutive ticks have met each
    rule's condition so debounce logic is internal.
    """

    def __init__(self, config: DecisionConfig = DEFAULT_CONFIG) -> None:
        self._config = config
        # Consecutive-tick counters for each rule's condition.
        # One count per reference the change is measured against (see state.py):
        # index 0 the reading at least W old, index 1 the oldest reading inside W.
        self._large_event_streak: list[int] = [0, 0]
        self._slow_bleed_streak: list[int] = [0, 0]

    @property
    def config(self) -> DecisionConfig:
        return self._config

    def decide(self, state: MonitorState) -> Decision:
        metrics = _metrics_snapshot(state)
        cfg = self._config

        # ----- 0. Nothing to measure against ------------------------------
        # Every rule compares with the first reading. If that reading was an empty
        # pool there is no floor and no percentage, and silence would read as calm.
        base = state.baseline
        if base is not None and base.liquidity_usd <= 0:
            return Decision(
                action=ACTION_ALERT,
                reason=(
                    "The pool was already empty when watching started: there is no "
                    "liquidity to watch, and no rule can fire until some arrives. "
                    "The rules will measure from the first reading that has any."
                ),
                metrics=metrics,
                kind=KIND_EMPTY_BASELINE,
            )

        # ----- 1. Critical floor (highest priority, no debounce) ---------
        baseline_pct = state.liquidity_vs_baseline_pct()
        if baseline_pct is not None and (1.0 + baseline_pct / 100.0) < cfg.critical_liq_ratio:
            # Once critical, latch the streaks to "armed" so subsequent
            # ticks of the same severity don't reset the slower paths.
            self._large_event_streak = [max(n, cfg.large_event_debounce) for n in self._large_event_streak]
            self._slow_bleed_streak = [max(n, cfg.slow_bleed_debounce) for n in self._slow_bleed_streak]
            return Decision(
                action=ACTION_EXECUTE,
                reason=(
                    f"Liquidity at {1.0 + baseline_pct / 100.0:.0%} of L0 "
                    f"(critical floor {cfg.critical_liq_ratio:.0%})"
                ),
                metrics=metrics,
                kind=KIND_CRITICAL_FLOOR,
            )

        # ----- 2 and 3. The windowed rules, once per reference ----------
        # Each reference has its own count of consecutive ticks. A rule fires when
        # it fires on either reference; the two are never added into one count.
        d10s = state.windowed_deltas(10)
        d60s = state.windowed_deltas(60)
        d300s = state.windowed_deltas(300)
        best: Decision = Decision(action=ACTION_NONE, reason=None, metrics=metrics)

        for ref in (0, 1):
            d10, d60, d300 = d10s[ref], d60s[ref], d300s[ref]

            # Large single event (10s window, with debounce)
            if d10 is not None and d10 <= cfg.large_event_pct:
                self._large_event_streak[ref] += 1
            else:
                self._large_event_streak[ref] = 0

            # Slow bleed (60s + 300s windows together)
            slow_bleed_condition = (
                d60 is not None
                and d300 is not None
                and d60 <= cfg.slow_bleed_60s_pct
                and d300 <= cfg.slow_bleed_300s_pct
            )
            if slow_bleed_condition:
                self._slow_bleed_streak[ref] += 1
            else:
                self._slow_bleed_streak[ref] = 0

            if self._large_event_streak[ref] >= cfg.large_event_debounce:
                d = Decision(
                    action=ACTION_EXECUTE,
                    reason=(
                        f"Large single event: ΔL_10s = {d10:.1f}% "
                        f"for {self._large_event_streak[ref]} consecutive tick(s)"
                    ),
                    metrics=metrics,
                    kind=KIND_LARGE_EVENT,
                )
                if d.severity > best.severity:
                    best = d

            if slow_bleed_condition:
                if self._slow_bleed_streak[ref] >= cfg.slow_bleed_debounce:
                    d = Decision(
                        action=ACTION_EXECUTE,
                        reason=(
                            f"Slow bleed escalated: ΔL_60s={d60:.1f}%, "
                            f"ΔL_300s={d300:.1f}% for {self._slow_bleed_streak[ref]} consecutive tick(s)"
                        ),
                        metrics=metrics,
                        kind=KIND_SLOW_BLEED,
                    )
                else:
                    d = Decision(
                        action=ACTION_ALERT,
                        reason=(
                            f"Slow bleed: ΔL_60s={d60:.1f}%, ΔL_300s={d300:.1f}%"
                        ),
                        metrics=metrics,
                        kind=KIND_SLOW_BLEED,
                    )
                if d.severity > best.severity:
                    best = d

        return best
