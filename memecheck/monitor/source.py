"""Async liquidity sources.

A monitor's `source` produces a stream: a `LiquidityEvent` for each
observation of the pool's reserves and derived price, and a `SourceGap` for
each poll that produced none. The rest of the monitor pipeline
(state → decision → action) consumes from this stream and does not care
which source produced it.

One implementation ships:

    DexScreenerPollSource
      Polls https://api.dexscreener.com/latest/dex/pairs/{chain}/{pairAddr}
      every `interval` seconds. Resolves the deepest pool for the token
      at construction time via the existing scanner's fetch_dex_pairs.
      No new runtime deps — uses stdlib urllib via asyncio.run_in_executor.

Why gaps are part of the stream: up to 0.7.2 a failed poll produced nothing
at all. A pool that was drained, delisted or simply unreachable therefore
looked, to the rest of the monitor, like a quiet pool — no tick, no decision,
no alert, nothing in the audit log — at the one moment the monitor exists for.
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Optional, Union

from memecheck.common.http import as_object, get_json
from memecheck.common.liquidity_math import derive_reserves
from memecheck.common.sources import fetch_dex_pairs


@dataclass(frozen=True)
class LiquidityEvent:
    """One snapshot of a pool's state."""

    ts: float                      # unix-epoch seconds, when this observation was made
    base_reserve: float            # reserves of the base (token-of-interest) side
    quote_reserve: float           # reserves of the quote (SOL/USDC/WETH) side
    quote_price_usd: float         # USD per 1 quote token
    liquidity_usd: float           # 2 * quote_reserve * quote_price_usd
    price_usd: float               # marginal price of base in USD
    source: str = "dexscreener-poll"
    chain: Optional[str] = None
    pair_address: Optional[str] = None
    fetch_duration_s: float = 0.0  # how long the HTTP poll took
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class SourceGap:
    """One poll that gave no reading."""

    ts: float                              # unix-epoch seconds of the failed poll
    consecutive_failures: int              # failed polls in a row, this one included
    error: str                             # what went wrong, in the source's words
    seconds_since_last_reading: Optional[float] = None   # None before the first reading
    pool_missing: bool = False             # the source answered, without the pool in it


StreamItem = Union[LiquidityEvent, SourceGap]


class LiquiditySource:
    """Abstract async source. Implementations override `stream()`."""

    def stream(self) -> AsyncIterator[StreamItem]:
        raise NotImplementedError


@dataclass
class _ResolvedPool:
    chain: str
    pair_address: str
    base_symbol: Optional[str]
    quote_symbol: Optional[str]
    dex_id: Optional[str]


def _resolve_pool(addr: str, forced_chain: Optional[str]) -> _ResolvedPool:
    """Find the deepest pool for `addr`, return its chain + pair address.

    Reuses the existing synchronous fetch_dex_pairs so the scanner's
    aggregation/chain-locking logic + GeckoTerminal fallback are shared.
    """
    primary, _pairs, err = fetch_dex_pairs(addr, forced_chain)
    if err or not primary:
        raise RuntimeError(f"Cannot resolve pool for {addr}: {err or 'no pair'}")
    chain = primary.get("chainId")
    pair_address = primary.get("pairAddress")
    if not chain or not pair_address:
        raise RuntimeError(
            f"DexScreener returned an incomplete pair for {addr}: chain={chain!r}, "
            f"pairAddress={pair_address!r}"
        )
    return _ResolvedPool(
        chain=str(chain),
        pair_address=str(pair_address),
        base_symbol=_block(primary.get("baseToken")).get("symbol"),
        quote_symbol=_block(primary.get("quoteToken")).get("symbol"),
        dex_id=primary.get("dexId"),
    )


def _block(x: Any) -> dict[str, Any]:
    """x when it is a JSON object, otherwise an empty one."""
    return x if isinstance(x, dict) else {}


def _is_zero(x: Any) -> bool:
    """True when x is a number (or a string holding one) equal to zero."""
    if x is None or isinstance(x, bool):
        return False
    try:
        return float(x) == 0.0
    except (TypeError, ValueError, OverflowError):
        return False


def _reports_empty_pool(pair: dict[str, Any]) -> bool:
    """True when the pair's liquidity block is there and says the pool holds nothing.

    Different from a block that is missing: missing is unknown, zero is a reading.
    """
    liq = pair.get("liquidity")
    if not isinstance(liq, dict):
        return False
    if _is_zero(liq.get("usd")):
        return True
    return liq.get("usd") is None and (_is_zero(liq.get("base")) or _is_zero(liq.get("quote")))


def _liquidity_as_0_7_2_worked_it_out(pair: dict[str, Any]) -> Optional[float]:
    """The dollar liquidity 0.7.2's arithmetic made of this answer. None where it made none.

    0.7.2 took the two reserves as they came when both were there (text "0", a
    negative number, `true`), multiplied by a quote-token price that could itself
    be negative or zero, and measured the result against its floor. Only the sign
    of this figure is used here: see `_event_from_pair`.
    """
    liq = pair.get("liquidity")
    if not isinstance(liq, dict):
        return None
    try:
        price_usd = float(pair["priceUsd"]) if pair.get("priceUsd") is not None else None
        price_native = float(pair["priceNative"]) if pair.get("priceNative") is not None else None
        if not price_usd or not price_native:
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
            return 2 * (float(liq["usd"]) / (2 * quote_price)) * quote_price
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    return None


def _empty_reading(pair: dict[str, Any], pool: _ResolvedPool, why: str) -> LiquidityEvent:
    """A reading of zero liquidity, with the last price shown only when it is one."""
    try:
        last_price = float(pair.get("priceUsd") or 0.0)
    except (TypeError, ValueError, OverflowError):
        last_price = 0.0
    if not (math.isfinite(last_price) and last_price >= 0):
        last_price = 0.0
    return LiquidityEvent(
        ts=time.time(),
        base_reserve=0.0,
        quote_reserve=0.0,
        quote_price_usd=0.0,
        liquidity_usd=0.0,
        price_usd=last_price,
        source="dexscreener-poll",
        chain=pool.chain,
        pair_address=pool.pair_address,
        raw={
            "chain": pool.chain,
            "pair_address": pool.pair_address,
            "dex_id": pool.dex_id,
            "empty_pool": True,
            "why": why,
        },
    )


def _event_from_pair(pair: dict[str, Any], pool: _ResolvedPool) -> Optional[LiquidityEvent]:
    """Build a LiquidityEvent from a DexScreener pair JSON. None if unusable.

    The liquidity is the figure 0.7.2's arithmetic gave whenever that is a finite
    number, so that the rules see the readings they saw:

      * zero or below (a reserve of "0" or of -0.5 next to a healthy dollar figure,
        a negative price, a quote token priced at nothing): a reading of zero.
        0.7.2 was under its floor at once on these. A reading of zero is never
        the baseline and never a reference for a later change, so it cannot blind
        the rules afterwards the way 0.7.2's figure below zero could;
      * above zero: that figure, also where the reserves next to it are not ones a
        pool can have (0.7.2 measured the quote side alone);
      * infinite or not a number: not taken. 0.7.2 took it, also for its baseline,
        after which every reading was "under the floor". Here the poll is read
        from whatever else it holds, and if that is nothing it is a failed poll.
    """
    as_before = _liquidity_as_0_7_2_worked_it_out(pair)
    if as_before is not None and as_before <= 0:
        return _empty_reading(pair, pool, "the figures put the liquidity at zero or below")
    try:
        derived = derive_reserves(pair)
    except (AttributeError, TypeError, ValueError):
        derived = None          # a liquidity block that is not an object, and the like
    if derived is not None and not (
        all(math.isfinite(v) and v >= 0 for v in derived) and math.isfinite(2 * derived[1] * derived[2])
    ):
        derived = None          # nan, inf, a negative reserve, or finite figures that multiply past a float
    if as_before is not None and math.isfinite(as_before):
        liquidity_usd = as_before
        base_r, quote_r, qp_usd = derived if derived is not None else (0.0, 0.0, 0.0)   # reserves unknown
    elif derived is not None:
        base_r, quote_r, qp_usd = derived
        liquidity_usd = 2 * quote_r * qp_usd
    elif _reports_empty_pool(pair):
        # A drained pool. Reserves cannot be derived from it, and it is the most
        # important reading there is: liquidity zero.
        return _empty_reading(pair, pool, "the pool reports no liquidity")
    else:
        return None
    price_usd_raw = pair.get("priceUsd")
    price_usd: Optional[float]
    try:
        price_usd = float(price_usd_raw) if price_usd_raw is not None else None
    except (TypeError, ValueError, OverflowError):
        price_usd = None
    if price_usd is not None and not (math.isfinite(price_usd) and price_usd >= 0):
        price_usd = None
    if price_usd is None:
        # Fall back to constant-product derived price.
        if base_r > 0:
            price_usd = (quote_r / base_r) * qp_usd
        elif as_before is not None and math.isfinite(as_before):
            price_usd = 0.0     # the liquidity is a reading; the price next to it is not one
        else:
            return None
    return LiquidityEvent(
        ts=time.time(),
        base_reserve=base_r,
        quote_reserve=quote_r,
        quote_price_usd=qp_usd,
        liquidity_usd=liquidity_usd,
        price_usd=price_usd,
        source="dexscreener-poll",
        chain=pool.chain,
        pair_address=pool.pair_address,
        raw={
            "chain": pool.chain,
            "pair_address": pool.pair_address,
            "dex_id": pool.dex_id,
        },
    )


# When migration auto-resolve fires, the source emits a short notice via the
# on_error callback (used as a generic notification channel) so the runner
# can log it to console + audit.
MIGRATION_NOTICE_PREFIX = "migration: "

# Migration trigger thresholds.
_MIGRATION_LIQ_DROP_FRACTION = 0.5      # current pool ≤50% of its initial depth
_MIGRATION_MIN_NEW_DEPTH_MULTIPLE = 1.5  # candidate pool ≥1.5× current depth
_MIGRATION_COOLDOWN_SECONDS = 60.0       # don't re-check more often than this


class DexScreenerPollSource(LiquiditySource):
    """Polls DexScreener's /pairs endpoint and yields LiquidityEvents.

    On construction, resolves the deepest pool for `addr` (so subsequent
    polls hit a single specific pair endpoint, not the token endpoint).
    Errors from individual polls are swallowed and reported via a callback;
    a single bad poll never crashes the stream.

    Liquidity-migration auto-resolve
    --------------------------------
    Pump.fun → Raydium migrations (and EVM dex hops) leave the original
    pool nearly empty while a new, deeper pool for the same token spins
    up. Without auto-resolve the monitor stays glued to the dead pool and
    reports zero liquidity forever. The source watches for this case:

      1. Current pool's liquidity drops below 50% of its initial depth.
      2. The deepest pool for the token (re-resolved via the token
         endpoint) is a *different* pair address AND has ≥1.5× the
         current watched depth.

    When both fire, the source switches its watched pool, re-baselines
    `_initial_liquidity_usd`, and emits a `migration:` notice via the
    error callback (also used as the notification channel for migrations).
    A 60-second cooldown prevents thrashing.
    """

    def __init__(
        self,
        addr: str,
        interval_seconds: float = 5.0,
        forced_chain: Optional[str] = None,
        on_error: Optional[Callable[[str], None]] = None,
        enable_migration_resolve: bool = True,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self._addr = addr
        self._interval = interval_seconds
        self._on_error = on_error or (lambda msg: None)
        # Resolve once, eagerly, so caller knows immediately if the token isn't tradable.
        self._pool = _resolve_pool(addr, forced_chain)
        self._forced_chain = forced_chain
        self._enable_migration = enable_migration_resolve
        self._initial_liquidity_usd: Optional[float] = None
        self._last_migration_check_ts: float = 0.0
        # Why the latest poll gave no reading, for the SourceGap the stream yields.
        self._last_error: str = ""
        self._last_error_pool_missing: bool = False

    def _fail(self, message: str, *, pool_missing: bool = False) -> None:
        self._last_error = message
        self._last_error_pool_missing = pool_missing
        self._on_error(f"poll error: {message}")

    @property
    def pool(self) -> _ResolvedPool:
        return self._pool

    def _poll_once(self) -> Optional[LiquidityEvent]:
        """One poll: a reading, or None with the reason recorded. Never raises.

        Whatever shape the answer takes, the stream has to survive it: a monitor
        that dies on one odd answer is silent from then on.
        """
        try:
            return self._poll()
        except Exception as e:  # noqa: BLE001
            self._fail(f"unexpected answer ({type(e).__name__})")
            return None

    def _poll(self) -> Optional[LiquidityEvent]:
        url = (
            f"https://api.dexscreener.com/latest/dex/pairs/"
            f"{self._pool.chain}/{self._pool.pair_address}"
        )
        t_start = time.monotonic()
        data = as_object(get_json(url), "DexScreener")
        fetch_s = time.monotonic() - t_start
        if "_error" in data:
            self._fail(str(data["_error"]))
            return None
        # /pairs endpoint returns either {"pair": {...}} or {"pairs": [...]}.
        pair = data.get("pair")
        if not pair:
            pairs = data.get("pairs")
            pair = pairs[0] if isinstance(pairs, list) and pairs else None
        if not isinstance(pair, dict):
            # The source answered and the pool is not in the answer.
            self._fail("empty pair payload", pool_missing=True)
            return None
        event = _event_from_pair(pair, self._pool)
        if event is None:
            self._fail("could not derive reserves")
            return None
        # Re-emit with the measured fetch duration attached.
        event = LiquidityEvent(
            ts=event.ts,
            base_reserve=event.base_reserve,
            quote_reserve=event.quote_reserve,
            quote_price_usd=event.quote_price_usd,
            liquidity_usd=event.liquidity_usd,
            price_usd=event.price_usd,
            source=event.source,
            chain=event.chain,
            pair_address=event.pair_address,
            fetch_duration_s=fetch_s,
            raw=event.raw,
        )
        # Lazy baseline on the first usable observation.
        if self._initial_liquidity_usd is None:
            self._initial_liquidity_usd = event.liquidity_usd
            return event
        # Check migration eligibility. Not on a reading of zero: an emptied pool is
        # the event this monitor exists for, and "at least 1.5 times the current
        # depth" is true of any other pool then, however small. And never at the
        # price of the reading: whatever the lookup does, the reading is returned.
        if self._enable_migration and not event.raw.get("empty_pool"):
            try:
                self._maybe_resolve_migration(event)
            except Exception as e:  # noqa: BLE001
                self._on_error(f"migration check failed ({type(e).__name__}); still watching the same pool")
        return event

    def _maybe_resolve_migration(self, event: LiquidityEvent) -> None:
        """If the watched pool's liquidity has collapsed AND a deeper pool
        for the same token now exists, switch over."""
        if not self._enable_migration:
            return
        if self._initial_liquidity_usd is None or self._initial_liquidity_usd <= 0:
            return
        if event.liquidity_usd >= _MIGRATION_LIQ_DROP_FRACTION * self._initial_liquidity_usd:
            return
        # Cooldown so we don't hammer the token endpoint when a pool is
        # legitimately dying.
        now = time.time()
        if now - self._last_migration_check_ts < _MIGRATION_COOLDOWN_SECONDS:
            return
        self._last_migration_check_ts = now

        try:
            candidate = _resolve_pool(self._addr, self._forced_chain)
        except RuntimeError:
            return
        if candidate.pair_address == self._pool.pair_address:
            return

        # Peek at candidate depth before committing.
        url = (
            f"https://api.dexscreener.com/latest/dex/pairs/"
            f"{candidate.chain}/{candidate.pair_address}"
        )
        data = get_json(url)
        if "_error" in data:
            return
        if not isinstance(data, dict):
            return
        listed = data.get("pairs")
        pair = data.get("pair") or (listed[0] if isinstance(listed, list) and listed else None)
        if not isinstance(pair, dict):
            return
        cand_event = _event_from_pair(pair, candidate)
        if cand_event is None:
            return
        if cand_event.liquidity_usd < _MIGRATION_MIN_NEW_DEPTH_MULTIPLE * event.liquidity_usd:
            return

        # Switch.
        old_pool = self._pool
        old_baseline = self._initial_liquidity_usd
        self._pool = candidate
        self._initial_liquidity_usd = cand_event.liquidity_usd
        self._on_error(
            MIGRATION_NOTICE_PREFIX
            + f"watched pool dropped to ${event.liquidity_usd:,.0f} "
              f"(<{_MIGRATION_LIQ_DROP_FRACTION*100:.0f}% of baseline "
              f"${old_baseline:,.0f}); new deepest pool has "
              f"${cand_event.liquidity_usd:,.0f}. Switching "
              f"{old_pool.dex_id or '?'}/{old_pool.pair_address[:8]}... "
              f"→ {candidate.dex_id or '?'}/{candidate.pair_address[:8]}..."
        )

    async def stream(self) -> AsyncIterator[StreamItem]:
        loop = asyncio.get_running_loop()
        failures = 0
        last_reading_ts: Optional[float] = None
        while True:
            event = await loop.run_in_executor(None, self._poll_once)
            if event is not None:
                failures = 0
                last_reading_ts = event.ts
                yield event
            else:
                failures += 1
                now = time.time()
                yield SourceGap(
                    ts=now,
                    consecutive_failures=failures,
                    error=self._last_error or "no reading",
                    seconds_since_last_reading=(
                        now - last_reading_ts if last_reading_ts is not None else None
                    ),
                    pool_missing=self._last_error_pool_missing,
                )
            await asyncio.sleep(self._interval)
