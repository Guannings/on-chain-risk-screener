"""Rolling state — the ring buffer of LiquidityEvents and derived metrics.

Pure logic, no I/O. The runner pushes events in; the decision engine reads
windowed deltas out. State is intentionally simple: a bounded deque of
events keyed by timestamp.

Math (from the design doc):

    L_t                 = liquidity right now (most recent event)
    L_0                 = baseline (first event we observed when watch started)
    ΔL_W = (L_t - L_{t-W}) / L_{t-W}    over a window of W seconds

There are two readings of "the change over the last W seconds":

  1. against the most recent reading taken at least W seconds before the
     latest one: the last thing known at that moment. It is not used when it
     is older than 2·W, because a reading from an hour ago says nothing about
     the last ten seconds.
  2. against the OLDEST reading inside the last W seconds, once the buffer
     spans W seconds. This is the only reference 0.7.2 used.

Why both. With readings exactly 5.0 s apart the two give the same answer.
Real polls arrive 5.05 to 5.64 s apart (a 5 s sleep plus the request), and
then reference 2 for the 10-second window is only ever one reading back: a
drop that happened in one step is seen on one tick and gone on the next, so
a rule asking for it on two ticks in a row could not fire. Reference 1 was
added for that. Reference 2 is kept because without it some falls 0.7.2
caught would be caught a tick later, or (a fall of 20.3% read against a
slightly low reading) not at all, and after a gap in the readings
reference 1 can be too old to use while reference 2 is there.

The decision engine runs each windowed rule on each reference SEPARATELY,
with a count of consecutive ticks per reference, and the rule fires when it
fires on either (`windowed_deltas`). The two are never mixed inside one
count: a single reading that is too high shows as a fall against
reference 2 on the next tick and against reference 1 on the tick after,
and counting those as "two ticks in a row" would fire on a pool that lost
nothing. `windowed_delta_pct`, the lower of the two, is what is displayed.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Optional

from memecheck.monitor.source import LiquidityEvent


# Cover ~40 minutes at 5s polling — way more than the 5-minute slow-bleed window.
_DEFAULT_BUFFER_SIZE: int = 512


@dataclass
class MonitorState:
    """Rolling state for a single monitored pool."""

    buffer_size: int = _DEFAULT_BUFFER_SIZE
    _events: Deque[LiquidityEvent] = field(init=False, repr=False)
    _baseline: Optional[LiquidityEvent] = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self._events = deque(maxlen=self.buffer_size)

    # ------------------------- mutation ----------------------------------

    def add(self, event: LiquidityEvent) -> None:
        # The baseline is the first reading of a pool that has something in it. A
        # watch started before the pool is funded takes its baseline when the
        # liquidity arrives, as 0.7.2 did (there an empty pool gave no reading at
        # all); until then the baseline is the empty first reading and the
        # decision engine says so.
        if self._baseline is None or (self._baseline.liquidity_usd <= 0 < event.liquidity_usd):
            self._baseline = event
        self._events.append(event)

    # ------------------------- accessors ---------------------------------

    @property
    def count(self) -> int:
        return len(self._events)

    @property
    def current(self) -> Optional[LiquidityEvent]:
        return self._events[-1] if self._events else None

    @property
    def baseline(self) -> Optional[LiquidityEvent]:
        """The first reading with liquidity in it (the very first one until there is one). Used as L_0."""
        return self._baseline

    # ------------------------- derived metrics ---------------------------

    def liquidity_vs_baseline_pct(self) -> Optional[float]:
        """(L_t / L_0 - 1) * 100. None until we have at least one event."""
        if self._baseline is None or self.current is None:
            return None
        base = self._baseline.liquidity_usd
        if base <= 0:
            return None
        return (self.current.liquidity_usd / base - 1.0) * 100.0

    def reading_before(self, window_seconds: float) -> Optional[LiquidityEvent]:
        """The reading that stands for "W seconds ago", or None.

        The most recent reading at least `window_seconds` older than the latest,
        provided it is not more than twice that old.
        """
        cur = self.current
        if cur is None:
            return None
        newest_allowed = cur.ts - window_seconds
        # Buffer is small (≤512); a linear scan from the newest is fine and explicit.
        for ev in reversed(self._events):
            if ev is cur or ev.ts > newest_allowed:
                continue
            return ev if ev.ts >= cur.ts - 2 * window_seconds else None
        return None

    def oldest_reading_inside(self, window_seconds: float) -> Optional[LiquidityEvent]:
        """The reference 0.7.2 used: the oldest reading inside the last W seconds.

        None until the buffer spans W seconds (so that a "60s delta" is not
        computed from 10s of observations), and when the only reading inside the
        window is the latest one.
        """
        cur = self.current
        if cur is None or len(self._events) < 2:
            return None
        if cur.ts - self._events[0].ts < window_seconds:
            return None
        cutoff = cur.ts - window_seconds
        for ev in self._events:
            if ev.ts >= cutoff:
                return None if ev is cur else ev
        return None

    def windowed_deltas(self, window_seconds: float) -> tuple[Optional[float], Optional[float]]:
        """ΔL_W as a percentage against each reference, kept apart.

        (against the reading at least W old, against the oldest reading inside W).
        Each is None when its reference is not there or reads zero. The rules are
        run on each of the two separately; see the module docstring.
        """
        cur = self.current
        if cur is None:
            return None, None

        def change(ref: Optional[LiquidityEvent]) -> Optional[float]:
            if ref is None or ref.liquidity_usd <= 0:
                return None
            return (cur.liquidity_usd / ref.liquidity_usd - 1.0) * 100.0

        return change(self.reading_before(window_seconds)), change(self.oldest_reading_inside(window_seconds))

    def windowed_delta_pct(self, window_seconds: float) -> Optional[float]:
        """The lower of the two changes: the figure that is displayed. None when neither is there."""
        changes = [c for c in self.windowed_deltas(window_seconds) if c is not None]
        return min(changes) if changes else None

    def window_covered(self, window_seconds: float) -> bool:
        """True iff the buffer holds at least `window_seconds` of history."""
        if self.current is None or self._events[0] is self.current:
            return False
        span = self.current.ts - self._events[0].ts
        return span >= window_seconds
