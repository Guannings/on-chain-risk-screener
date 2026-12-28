"""CEX perp event source — polls Kraken Futures for live ticker data.

Drop-in replacement for the DEX `DexScreenerPollSource` so the existing
state + decision + alert pipeline can monitor centralised perpetuals
without changes downstream.

Produces `CexPerpEvent` instead of `LiquidityEvent` because the per-tick
data shape is different: CEX perps don't have "liquidity in USD" as the
primary signal — funding rate, basis, and open interest matter more.

A poll that gives no reading puts a `SourceGap` into the stream, as the DEX
source does, so that the monitor can say it is blind. Up to 0.7.2 a failed
poll produced nothing, and an exchange that stopped answering looked like a
quiet market.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Optional, Union

from memecheck.common.cex_health import fetch_cex_ticker
from memecheck.common.cex_health import _f as _rate
from memecheck.common.format import number
from memecheck.monitor.source import SourceGap


@dataclass(frozen=True)
class CexPerpEvent:
    """One snapshot of a CEX perp's state."""

    ts: float
    symbol: str
    mark: float
    index: Optional[float]
    funding_per_8h_pct: Optional[float]
    funding_next_pct: Optional[float]
    basis_pct: Optional[float]
    vol_24h_usd: Optional[float]
    open_interest_usd: Optional[float]
    spread_bps: Optional[float]
    change_24h_pct: Optional[float]
    source: str = "kraken-futures"
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


class CexPerpPollSource:
    """Polls Kraken Futures /tickers and yields CexPerpEvent per cycle."""

    def __init__(
        self,
        symbol: str,
        interval_seconds: float = 30.0,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self._symbol = symbol.upper().lstrip("$")
        self._interval = interval_seconds
        self._on_error = on_error or (lambda msg: None)
        # Eager resolution so the user gets immediate feedback if the symbol
        # isn't listed.
        ticker = fetch_cex_ticker(symbol)
        if ticker is None:
            raise RuntimeError(
                f"Symbol {self._symbol} not found on Kraken Futures"
            )
        self._first_ticker: Optional[dict[str, Any]] = ticker
        self._last_error: str = ""

    def _fail(self, message: str) -> None:
        self._last_error = message
        self._on_error(f"poll error: {message}")

    @property
    def symbol(self) -> str:
        return self._symbol

    def _poll_once(self) -> Optional[CexPerpEvent]:
        """One poll: a reading, or None with the reason recorded. Never raises."""
        try:
            return self._poll()
        except Exception as e:  # noqa: BLE001
            self._fail(f"unexpected answer ({type(e).__name__})")
            return None

    def _poll(self) -> Optional[CexPerpEvent]:
        # Reuse the eager first fetch for the first tick so we don't waste
        # an extra round trip.
        ticker: Optional[dict[str, Any]]
        if self._first_ticker is not None:
            ticker = self._first_ticker
            self._first_ticker = None
        else:
            ticker = fetch_cex_ticker(self._symbol)
        if ticker is None:
            # fetch_cex_ticker gives None both when Kraken does not answer and when
            # its answer no longer has the contract; the two cannot be told apart here.
            self._fail(f"no ticker for {self._symbol} (Kraken did not answer, or no longer lists it)")
            return None
        return self._event_from_ticker(ticker)

    def _event_from_ticker(self, t: dict[str, Any]) -> Optional[CexPerpEvent]:
        def _f(x: Any) -> Optional[float]:
            return number(x)       # finite numbers only: nan, inf and oversized integers are "not there"

        mark = _f(t.get("markPrice"))
        index = _f(t.get("indexPrice"))
        if mark is None or mark <= 0:
            self._fail("missing or zero mark price")
            return None

        # The funding rate is compared with a threshold, so it is read as `cex-check`
        # reads it: a rate too large to hold is a huge rate, and still alerts.
        raw_fund = _rate(t.get("fundingRate"))
        raw_fund_pred = _rate(t.get("fundingRatePrediction"))
        funding_8h_pct = (raw_fund / mark) * 8 * 100 if raw_fund is not None else None
        funding_next_pct = (
            (raw_fund_pred / mark) * 8 * 100 if raw_fund_pred is not None else None
        )

        basis_pct = (
            ((mark - index) / index * 100) if (index is not None and index > 0) else None
        )

        vol24 = _f(t.get("vol24h"))
        vol_usd = vol24 * mark if vol24 is not None else None
        oi = _f(t.get("openInterest"))
        oi_usd = oi * mark if oi is not None else None

        bid = _f(t.get("bid"))
        ask = _f(t.get("ask"))
        spread_bps = (
            ((ask - bid) / mark * 10_000) if (bid is not None and ask is not None) else None
        )

        return CexPerpEvent(
            ts=time.time(),
            symbol=self._symbol,
            mark=mark,
            index=index,
            funding_per_8h_pct=funding_8h_pct,
            funding_next_pct=funding_next_pct,
            basis_pct=basis_pct,
            vol_24h_usd=vol_usd,
            open_interest_usd=oi_usd,
            spread_bps=spread_bps,
            change_24h_pct=_f(t.get("change24h")),
        )

    async def stream(self) -> AsyncIterator[Union[CexPerpEvent, SourceGap]]:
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
                )
            await asyncio.sleep(self._interval)
