"""Maintenance-margin schedules for CEX perpetuals.

Exchanges do not use one maintenance-margin ratio (MMR). Each contract has a
schedule in which the ratio rises with the size of the position, and the ratio
decides how far the liquidation price is from the entry:

    distance to liquidation  ~  1 / leverage  -  MMR

A higher MMR puts liquidation closer. Using a ratio that is too low makes a
position look safer than it is.

What is in this module, and how far each part can be trusted
------------------------------------------------------------
kraken-futures
    Kraken lists every contract's margin levels on a public endpoint
    (`/derivatives/api/v3/instruments`). What is read here is the contract's
    DEFAULT list, the field `marginLevels` (on 2026-12-28 identical to
    `retailMarginLevels` for all 195 linear perpetuals). `fetch_kraken_schedule`
    reads it live, and the CLI uses it whenever a symbol is given.

    The same endpoint carries other, named schedules under `marginSchedules`
    (`europa`, `europa_crypto`, `dlt`, `dlt_onboarding`, each with a retail and
    a professional list). None of them is laxer than the default list and most
    are stricter: for BTC, 10% initial and 5% maintenance under `europa`
    against 1% and 0.5% by default (the `dlt` professional lists equalled the
    default for most contracts). THEY ARE NOT READ. Whether one of them applies depends on the account; if it
    does, pass the figure with `--maint-margin`.

    The built-in Kraken tables below are a copy of the default lists taken on
    2026-12-28, used when the live read fails or no symbol is known: exact for
    BTC, ETH, SOL and fourteen large contracts. For any other symbol, and for
    no symbol at all, a strict list is used (5% from the first dollar, shared
    that day by 55 contracts; 194 of the 195 started at or below it), because
    a fallback that guesses should guess on the side of caution. The plan says
    which one it used.

bybit, deribit
    PLACEHOLDERS. Round numbers that are not the venues' schedules. On
    2026-12-28 Bybit's own BTCUSDT list (its `/v5/market/risk-limit` endpoint)
    had 35 steps starting at 0.33% up to $300,000 and 0.5% up to $2,000,000;
    the placeholder has six steps starting at 0.4%. Deribit's public instrument
    endpoint gave a maximum leverage and no schedule. The plan labels these as
    placeholders. Look the contract up at the venue before trusting them.

History: up to 0.7.2 this file called all three tables "publicly published"
and gave Kraken one table for every contract: 0.4% up to $50,000, 1% up to
$500,000, 2.5% up to $2,000,000, 5% above. No Kraken contract has 0.4%; the
lowest is 0.5% (BTC, ETH and SOL only), XRP starts at 1%, and 123 of the 195
contracts start at 2.5% or more. So for positions up to $50,000 every plan
showed liquidation further from the entry than it is, and above that the old
table could be wrong in either direction (for a $100,000 BTC position it said
1% where Kraken's list says 0.5%).
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from typing import Any, Iterable, Optional


@dataclass(frozen=True)
class MMRTier:
    """One step of a schedule: positions up to `max_notional_usd` use this MMR."""

    max_notional_usd: float
    mmr: float                  # decimal, e.g. 0.005 = 0.5%
    max_leverage: int           # 1 / initial margin, rounded down
    initial_margin: Optional[float] = None   # decimal; None in the placeholder tables


def _from_lower_bounds(levels: Iterable[tuple[float, float, float]]) -> tuple[MMRTier, ...]:
    """Build a schedule from (from_notional_usd, initial_margin, maintenance_margin) rows.

    That is how Kraken states it: each level applies from its own lower limit up
    to the next level's. The step holding a position is the one whose ceiling
    is the first above the position's notional.
    """
    rows = sorted(levels)
    out: list[MMRTier] = []
    for i, (_lower, initial, maintenance) in enumerate(rows):
        ceiling = rows[i + 1][0] if i + 1 < len(rows) else float("inf")
        out.append(MMRTier(
            max_notional_usd=ceiling,
            mmr=maintenance,
            max_leverage=max(1, int(1.0 / initial + 1e-9)),
            initial_margin=initial,
        ))
    return tuple(out)


# ----------------------------- Kraken Futures ----------------------------

KRAKEN_SNAPSHOT_DATE: str = "2026-12-28"
KRAKEN_INSTRUMENTS_URL: str = "https://futures.kraken.com/derivatives/api/v3/instruments"

# (initial margin, maintenance margin) of the steps the large contracts share.
_KRAKEN_LARGE_STEPS = (
    (0.02, 0.01), (0.04, 0.02), (0.05, 0.025), (0.10, 0.05), (0.20, 0.10), (0.30, 0.15), (0.50, 0.25),
)


def _kraken_large(*lower_bounds: float, first: Optional[tuple[float, float]] = None) -> tuple[MMRTier, ...]:
    steps = ((first,) if first else ()) + _KRAKEN_LARGE_STEPS
    assert len(steps) == len(lower_bounds)
    return _from_lower_bounds((lo, im, mm) for lo, (im, mm) in zip(lower_bounds, steps))


_M = 1_000_000.0
_KRAKEN_BTC = _kraken_large(0, 1 * _M, 3 * _M, 5 * _M, 10 * _M, 30 * _M, 50 * _M, 150 * _M, first=(0.01, 0.005))
_KRAKEN_ETH = _kraken_large(0, 0.5 * _M, 2 * _M, 5 * _M, 10 * _M, 30 * _M, 50 * _M, 150 * _M, first=(0.01, 0.005))
_KRAKEN_SOL = _kraken_large(0, 0.2 * _M, 2 * _M, 5 * _M, 10 * _M, 30 * _M, 50 * _M, 150 * _M, first=(0.01, 0.005))
# ADA, AVAX, BNB, DOGE, HYPE, LINK, LTC, NEAR, PEPE, SUI, UNI, XAUT, XRP and ZEC shared this one.
_KRAKEN_MAJOR = _kraken_large(0, 2 * _M, 5 * _M, 10 * _M, 30 * _M, 50 * _M, 150 * _M)
_KRAKEN_MAJOR_SYMBOLS = (
    "ADA", "AVAX", "BNB", "DOGE", "HYPE", "LINK", "LTC", "NEAR", "PEPE", "SUI", "UNI", "XAUT", "XRP", "ZEC",
)
# The list the largest number of contracts shared (65 of 195). Kept for the record;
# it is not the fallback, because 58 contracts start higher than its 2.5%.
_KRAKEN_COMMON = _from_lower_bounds((
    (0, 0.05, 0.025), (25_000, 0.10, 0.05), (250_000, 0.20, 0.10), (1 * _M, 0.30, 0.15), (3 * _M, 0.50, 0.25),
))
# The fallback for a symbol that is not listed above, and for no symbol: the list
# 55 contracts shared, 5% maintenance from the first dollar. Of the 195 default
# lists, 194 start at or below 5% (one starts at 10%).
_KRAKEN_STRICT = _from_lower_bounds((
    (0, 0.10, 0.05), (250_000, 0.20, 0.10), (1 * _M, 0.30, 0.15), (2 * _M, 0.50, 0.25),
))

_KRAKEN_BY_SYMBOL: dict[str, tuple[MMRTier, ...]] = {
    "BTC": _KRAKEN_BTC, "XBT": _KRAKEN_BTC, "ETH": _KRAKEN_ETH, "SOL": _KRAKEN_SOL,
    **{symbol: _KRAKEN_MAJOR for symbol in _KRAKEN_MAJOR_SYMBOLS},
}


def schedule_from_kraken_levels(levels: Any) -> Optional[tuple[MMRTier, ...]]:
    """Turn one instrument's `marginLevels` into a schedule; None if it cannot be read.

    Linear (PF_) contracts state each level's lower limit in quote currency,
    `numNonContractUnits`. Anything else, or any value out of range, gives None
    so that the caller falls back to the built-in table and says so.
    """
    if not isinstance(levels, list) or not levels:
        return None
    rows: list[tuple[float, float, float]] = []
    for level in levels:
        if not isinstance(level, dict):
            return None
        numbers: list[float] = []
        for key in ("numNonContractUnits", "initialMargin", "maintenanceMargin"):
            value = level.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            numbers.append(float(value))
        lower, initial, maintenance = numbers
        if lower < 0 or not 0 < maintenance < initial <= 1:
            return None
        rows.append((lower, initial, maintenance))
    if min(row[0] for row in rows) != 0 or len({row[0] for row in rows}) != len(rows):
        return None
    return _from_lower_bounds(rows)


def fetch_kraken_schedule(symbol: str) -> Optional[tuple[MMRTier, ...]]:
    """The symbol's default margin levels (`marginLevels`), read from Kraken. None on any failure.

    The named schedules the endpoint also carries (as strict or stricter) are not
    read; see the module docstring.
    """
    from memecheck.common.funding import _kraken_perp_symbol
    from memecheck.common.http import get_json

    data = get_json(KRAKEN_INSTRUMENTS_URL)
    if not isinstance(data, dict) or "_error" in data:
        return None
    target = _kraken_perp_symbol(symbol)
    for instrument in data.get("instruments") or []:
        if isinstance(instrument, dict) and instrument.get("symbol") == target:
            return schedule_from_kraken_levels(instrument.get("marginLevels"))
    return None


# ----------------------------- placeholders -------------------------------
# NOT the venues' schedules (see the module docstring). Kept so that
# `--venue bybit` and `--venue deribit` keep working; every plan built on them
# is labelled.

_BYBIT_BTC: tuple[MMRTier, ...] = (
    MMRTier(max_notional_usd=2_000_000,   mmr=0.0040, max_leverage=100),
    MMRTier(max_notional_usd=5_000_000,   mmr=0.0050, max_leverage=100),
    MMRTier(max_notional_usd=10_000_000,  mmr=0.0075, max_leverage=50),
    MMRTier(max_notional_usd=20_000_000,  mmr=0.0100, max_leverage=20),
    MMRTier(max_notional_usd=50_000_000,  mmr=0.0150, max_leverage=10),
    MMRTier(max_notional_usd=float("inf"),mmr=0.0250, max_leverage=5),
)

_BYBIT_DEFAULT: tuple[MMRTier, ...] = (
    MMRTier(max_notional_usd=100_000,    mmr=0.005, max_leverage=50),
    MMRTier(max_notional_usd=500_000,    mmr=0.010, max_leverage=25),
    MMRTier(max_notional_usd=2_000_000,  mmr=0.025, max_leverage=10),
    MMRTier(max_notional_usd=float("inf"),mmr=0.050, max_leverage=5),
)

_DERIBIT_BTC: tuple[MMRTier, ...] = (
    MMRTier(max_notional_usd=100_000,    mmr=0.0050, max_leverage=50),
    MMRTier(max_notional_usd=500_000,    mmr=0.0100, max_leverage=25),
    MMRTier(max_notional_usd=2_000_000,  mmr=0.0250, max_leverage=10),
    MMRTier(max_notional_usd=float("inf"),mmr=0.0500, max_leverage=5),
)

_DERIBIT_DEFAULT: tuple[MMRTier, ...] = _DERIBIT_BTC

_PLACEHOLDER_TABLES: dict[str, dict[str, tuple[MMRTier, ...]]] = {
    "bybit": {
        "_default": _BYBIT_DEFAULT,
        "BTC":      _BYBIT_BTC,
    },
    "deribit": {
        "_default": _DERIBIT_DEFAULT,
        "BTC":      _DERIBIT_BTC,
    },
}

PLACEHOLDER_VENUES: tuple[str, ...] = tuple(sorted(_PLACEHOLDER_TABLES))

# Default venue when none is specified. Kraken Futures matches the rest
# of the codebase's "primary source" assumption.
DEFAULT_VENUE: str = "kraken-futures"

# Other spellings people type for a venue.
VENUE_ALIASES: dict[str, str] = {"kraken": "kraken-futures", "krakenfutures": "kraken-futures"}


def normalise_venue(name: Optional[str]) -> Optional[str]:
    """'Kraken' -> 'kraken-futures'; other names lower-cased; None stays None."""
    if not name or not name.strip():
        return None
    key = name.strip().lower()
    return VENUE_ALIASES.get(key, key)

# Fallback when a venue isn't recognised: 0.5% constant (matches the
# previous hardcoded planner default).
_FALLBACK_TIER: MMRTier = MMRTier(
    max_notional_usd=float("inf"), mmr=0.005, max_leverage=20
)


# ----------------------------- public API --------------------------------


def _clean(symbol: Optional[str]) -> str:
    return (symbol or "").upper().lstrip("$")


def kraken_copy_has(symbol: Optional[str]) -> bool:
    """True when the built-in copy holds this symbol's own list (not the strict stand-in)."""
    return _clean(symbol) in _KRAKEN_BY_SYMBOL


def kraken_table(symbol: Optional[str]) -> tuple[tuple[MMRTier, ...], str]:
    """The built-in Kraken list for a symbol, and a few words on which one it is."""
    sym = _clean(symbol)
    if not sym:
        return _KRAKEN_STRICT, "no symbol given, so a strict one (5% from the first dollar)"
    if sym in _KRAKEN_BY_SYMBOL:
        return _KRAKEN_BY_SYMBOL[sym], f"{sym}'s"
    return _KRAKEN_STRICT, f"{sym} is not in it, so a strict one (5% from the first dollar)"


def step_for(schedule: tuple[MMRTier, ...], notional_usd: float) -> MMRTier:
    """The step of a Kraken-style schedule that holds a position of this size.

    A level starts AT its lower limit, so a position exactly on a boundary is
    in the upper level.
    """
    ceilings = [t.max_notional_usd for t in schedule]
    idx = bisect_right(ceilings, notional_usd)
    return schedule[min(idx, len(schedule) - 1)]


def lookup_mmr_tier(
    venue: Optional[str],
    symbol: Optional[str],
    notional_usd: float,
) -> MMRTier:
    """Return the built-in MMR step for the given position notional.

    Kraken: the copy of its published schedule described at the top of this
    file. Bybit and Deribit: the placeholder tables. Any other venue: a
    constant 0.5%, so that scripts which never named a venue keep their
    previous behaviour.
    """
    v = (venue or DEFAULT_VENUE).lower()
    if v == "kraken-futures":
        return step_for(kraken_table(symbol)[0], notional_usd)
    if v not in _PLACEHOLDER_TABLES:
        return _FALLBACK_TIER
    table = _PLACEHOLDER_TABLES[v].get(_clean(symbol)) or _PLACEHOLDER_TABLES[v]["_default"]

    # Placeholder tiers are "up to and including" their ceiling.
    ceilings = [t.max_notional_usd for t in table]
    idx = bisect_left(ceilings, notional_usd)
    if idx >= len(table):
        return table[-1]
    return table[idx]


def supported_venues() -> list[str]:
    return sorted(["kraken-futures", *_PLACEHOLDER_TABLES])
