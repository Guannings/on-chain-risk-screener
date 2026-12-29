"""Isolated-margin liquidation-price calculator.

Independent of the screening pipeline — useful on its own as a sanity
check before opening a leveraged position. Ignores funding, slippage,
and venue-specific liquidation auctions, all of which make real
liquidations closer to entry than this formula suggests.

The margin posted is 1/L of the position. When that is not above the
maintenance margin, the position is liquidated the moment it opens: the
liquidation price is the entry itself. Up to 0.7.2 the formula was applied
regardless, and at 250x it printed a long's liquidation price ABOVE the entry
as "a 0.1% adverse move wipes you".
"""

from __future__ import annotations

from typing import Any

DEFAULT_MAINT_MARGIN: float = 0.005


def liquidated_at_once(leverage: float, maint_margin: float = DEFAULT_MAINT_MARGIN) -> bool:
    """True when the margin posted at this leverage is not above the maintenance margin."""
    return 1 / leverage <= maint_margin


def liquidation_price(
    entry: float, leverage: float, side: str = "long", maint_margin: float = DEFAULT_MAINT_MARGIN
) -> float:
    """Approx isolated-margin liquidation price.
       long:  P_liq = P * (1 - 1/L + mm)
       short: P_liq = P * (1 + 1/L - mm)
       and never on the far side of the entry: there it is the entry."""
    if side == "long":
        return min(entry * (1 - 1 / leverage + maint_margin), entry)
    return max(entry * (1 + 1 / leverage - maint_margin), entry)


def liq_report(entry: float, leverage: float) -> None:
    print("\n=== LIQUIDATION MATH (isolated margin, approx) ===")
    if liquidated_at_once(leverage):
        print(
            f"  At {leverage}x the margin posted is {100 / leverage:.2f}% of the position, not above "
            f"the maintenance margin of {DEFAULT_MAINT_MARGIN * 100:.2f}%: a position opened "
            "like this is liquidated at once, on either side."
        )
        return
    for side in ("long", "short"):
        lp = liquidation_price(entry, leverage, side)
        move = abs(lp - entry) / entry * 100
        print(
            f"  {side.upper():5s} @ {leverage}x  ->  liq price {lp:.10g}  "
            f"(a {move:.1f}% adverse move wipes you)"
        )
    print(
        "  Reminder: memecoins do double-digit % candles routinely. "
        "Above ~3x, noise alone liquidates you before any thesis plays out."
    )


def liq_report_dict(entry: float, leverage: float) -> dict[str, Any]:
    out: dict[str, Any] = {
        "entry": entry, "leverage": leverage,
        "liquidated_at_once": liquidated_at_once(leverage), "sides": {},
    }
    for side in ("long", "short"):
        lp = liquidation_price(entry, leverage, side)
        out["sides"][side] = {
            "liq_price": lp,
            "adverse_move_pct": abs(lp - entry) / entry * 100,
        }
    return out
