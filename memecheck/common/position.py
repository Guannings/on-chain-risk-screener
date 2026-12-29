"""Position-sizing / R-multiple trade planner.

Pure math. Given account size, risk tolerance, entry, and stop, computes the
single position that risks exactly the user's chosen fraction of account if
stopped out — plus TP prices for R-multiple targets, expected fees and
funding, and a liquidation-distance safety check.

All formulas:

    Dollar risk:          R = A · risk_pct / 100
    SL distance:          d_sl = |P_entry - P_stop| / P_entry
    Position notional:    N = R / d_sl
    Quantity:             q = N / P_entry
    Liquidation (long):   P_liq = P_entry · (1 - 1/L + mm)
    Liquidation (short):  P_liq = P_entry · (1 + 1/L - mm)
    TP at kR (long):      P_tp = P_entry + k · (P_entry - P_stop)
    TP at kR (short):     P_tp = P_entry - k · (P_stop - P_entry)
    Round-trip fee:       N · fee_bps / 10_000
    Funding over t hours: N · funding_pct_8h / 100 · (t / 8)

The math intentionally ignores slippage on the fill, stop hunts and ADL
events. The whole point is to make the position-sizing decision
deterministic before the trade — the messy real-world deltas are listed in
the printed reminder so they're not forgotten.

Spot purchases (`spot=True`, what `prep` uses for a plain DEX buy) have no
leverage, no liquidation and no funding: the plan is the same sizing rule
with the pool's swap fee paid twice, and it is refused when the position
would not fit in the account.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Optional


# ----------------------------- defaults ----------------------------------

DEFAULT_RISK_PCT: float = 1.0
DEFAULT_TP_R: tuple[float, ...] = (1.0, 2.0, 3.0)
DEFAULT_MAINT_MARGIN: float = 0.005         # 0.5%
DEFAULT_FEE_BPS: int = 10                   # 0.10% round-trip (typical taker × 2 on majors)
DEFAULT_FUNDING_PCT_8H: float = 0.01        # 0.01% per 8h cycle (neutral baseline)
DEFAULT_HOLD_HOURS: float = 24.0
DEFAULT_SPOT_FEE_BPS: int = 60              # a 0.30% pool fee paid on the way in and on the way out

# Safety thresholds for the SL-vs-liquidation distance ratio.
_LIQ_RATIO_DANGER: float = 1.0              # SL >= liquidation: not a stop, just a liquidation
_LIQ_RATIO_WARN: float = 0.70               # SL is within 30% of liquidation distance


# ----------------------------- result ------------------------------------


@dataclass(frozen=True)
class TPScenario:
    r: float
    price: Optional[float]                   # None when the target is at or below a price of zero
    gross_pnl_usd: float
    net_pnl_usd: float


@dataclass(frozen=True)
class PositionPlan:
    # Echo of inputs (so JSON output is self-describing)
    account_usd: float
    risk_pct: float
    entry_price: float
    stop_price: float
    leverage_requested: Optional[float]
    fee_bps: int
    funding_pct_8h: float
    funding_pct_8h_next: Optional[float]
    hold_hours: float
    maint_margin: float
    maint_margin_source: str
    venue: Optional[str]
    symbol: Optional[str]

    # Derived classification
    side: str                                # "long" or "short"

    # Risk + size
    dollar_risk_usd: float
    sl_distance_pct: float
    position_notional_usd: float
    quantity: float
    leverage_used: float
    margin_required_usd: float

    # Liquidation safety
    liquidation_price: float
    liquidation_distance_pct: float
    sl_to_liq_ratio: float
    safety_level: str                        # "ok" | "warn" | "danger"
    safety_message: Optional[str]

    # Costs
    round_trip_fee_usd: float
    estimated_funding_usd: float

    # R-multiple TP scenarios
    tp_scenarios: list[TPScenario] = field(default_factory=list)

    # A plain purchase: no leverage, nothing to liquidate, no funding.
    spot: bool = False
    # Set when the position cannot be opened as planned: the margin it needs is more
    # than the account holds, the venue does not offer the leverage at that size, or
    # the margin posted is not above the maintenance margin.
    margin_message: Optional[str] = None
    # True when the maintenance margin came from the venue's own list for the contract
    # (Kraken's, live or copied), so that margin rising with size is modeled.
    maint_margin_from_venue_schedule: bool = False


# ----------------------------- core --------------------------------------


def asked_notional(account_usd: float, risk_pct: float, entry_price: float, stop_price: float) -> float:
    """The position at which hitting the stop loses exactly the risk.

    The arithmetic is 0.7.2's, step for step, and it is in one place: `prep`
    simulates the purchase at this size also when no plan can be made of it, and
    the size has to be the one 0.7.2 simulated.
    """
    dollar_risk = account_usd * (risk_pct / 100.0)
    sl_distance_pct = abs(entry_price - stop_price) / entry_price * 100.0
    return dollar_risk / (sl_distance_pct / 100.0)


def _not_finite(plan: Any) -> Optional[str]:
    """The name of the first figure in the plan that is not a finite number, or None."""
    import dataclasses

    for field_ in dataclasses.fields(plan):
        value = getattr(plan, field_.name)
        if field_.name == "sl_to_liq_ratio" and value == math.inf:
            continue            # infinite on purpose: the stop against a liquidation distance of zero
        if isinstance(value, float) and not math.isfinite(value):
            return field_.name
        if isinstance(value, (list, tuple)):
            for item in value:
                if dataclasses.is_dataclass(item):
                    inner = _not_finite(item)
                    if inner:
                        return f"{field_.name}.{inner}"
    return None


class SpotPositionTooLarge(ValueError):
    """The risk and the stop ask for a spot purchase larger than the account.

    Its own type because it is not a malformed number: `prep` still scans the
    token when this is the reason no plan can be made.
    """


def compute_plan(
    *,
    account_usd: float,
    risk_pct: float,
    entry_price: float,
    stop_price: float,
    leverage: Optional[float] = None,
    tp_r_multiples: Optional[list[float]] = None,
    maint_margin: Optional[float] = None,
    fee_bps: int = DEFAULT_FEE_BPS,
    funding_pct_8h: float = DEFAULT_FUNDING_PCT_8H,
    funding_pct_8h_next: Optional[float] = None,
    hold_hours: float = DEFAULT_HOLD_HOURS,
    venue: Optional[str] = None,
    symbol: Optional[str] = None,
    spot: bool = False,
    mmr_schedule: Optional[tuple[Any, ...]] = None,
) -> PositionPlan:
    """Size a position and describe it.

    `mmr_schedule` is a venue's own margin schedule for the contract, as
    `mmr_tiers.fetch_kraken_schedule` reads it live. Without it a Kraken plan
    uses the built-in copy of Kraken's schedule; an explicit `maint_margin`
    overrides both.
    """
    # nan and inf pass every comparison below in one direction or the other
    for name, value in (("account_usd", account_usd), ("risk_pct", risk_pct),
                        ("entry_price", entry_price), ("stop_price", stop_price),
                        ("leverage", leverage), ("maint_margin", maint_margin),
                        ("fee_bps", fee_bps), ("funding_pct_8h", funding_pct_8h),
                        ("funding_pct_8h_next", funding_pct_8h_next), ("hold_hours", hold_hours)):
        if value is not None and not math.isfinite(value):
            raise ValueError(f"{name} must be a finite number")
    if account_usd <= 0:
        raise ValueError("account_usd must be positive")
    if risk_pct <= 0 or risk_pct > 100:
        raise ValueError("risk_pct must be in (0, 100]")
    if leverage is not None and leverage <= 0:
        raise ValueError("leverage must be above zero (leave it out for the minimum that fits)")
    for k in tp_r_multiples or ():
        if not (math.isfinite(k) and k > 0):
            raise ValueError("take-profit multiples must be above zero")
    if entry_price <= 0 or stop_price <= 0:
        raise ValueError("prices must be positive")
    if entry_price == stop_price:
        raise ValueError("entry_price and stop_price cannot be equal")
    if maint_margin is not None and (maint_margin < 0 or maint_margin >= 1):
        raise ValueError("maint_margin must be in [0, 1)")
    if hold_hours < 0:
        raise ValueError("hold_hours must be non-negative")
    if fee_bps < 0:
        raise ValueError("fee_bps must be non-negative")
    if spot and stop_price > entry_price:
        raise ValueError(
            "a stop above the entry describes a short, and a spot purchase cannot be short"
        )
    if spot and leverage is not None and leverage > 1:
        raise ValueError("a spot purchase has no leverage")

    side = "long" if stop_price < entry_price else "short"
    tp_multiples = list(tp_r_multiples) if tp_r_multiples else list(DEFAULT_TP_R)

    dollar_risk = account_usd * (risk_pct / 100.0)
    sl_distance_pct = abs(entry_price - stop_price) / entry_price * 100.0

    # Position sized so that hitting the stop loses exactly dollar_risk.
    position_notional = asked_notional(account_usd, risk_pct, entry_price, stop_price)
    quantity = position_notional / entry_price

    # Leverage: caller's value if given; else minimum needed to fit the trade.
    if spot:
        if position_notional > account_usd * (1 + 1e-9):
            raise SpotPositionTooLarge(
                f"risking {risk_pct:g}% with a stop {sl_distance_pct:.2f}% away needs a "
                f"position of ${position_notional:,.2f}, more than the ${account_usd:,.2f} "
                "account. A spot purchase cannot be larger than the account: widen the "
                "stop or lower the risk."
            )
        leverage_used = 1.0
    elif leverage is None:
        leverage_used = max(1.0, position_notional / account_usd)
    else:
        leverage_used = float(leverage)
    margin_required = position_notional / leverage_used
    margin_message: Optional[str] = None
    if margin_required > account_usd * (1 + 1e-9):
        margin_message = (
            f"DANGER: the position needs ${margin_required:,.2f} of margin at "
            f"{leverage_used:g}x and the account holds ${account_usd:,.2f}. "
            "It cannot be opened: lower the risk, widen the stop, or raise the leverage."
        )

    # Resolve the maintenance margin.
    # Precedence: explicit --maint-margin > the venue's schedule read live >
    # the built-in table for the venue > legacy default.
    mmr_effective: float
    mmr_source: str
    from memecheck.common.mmr_tiers import normalise_venue
    venue_label = normalise_venue(venue) or "kraken-futures"
    step: Any = None      # the step of a Kraken-style list, when one was used
    own_list = False      # ... and whether that list is the contract's own, not the strict stand-in
    if spot:
        mmr_effective = 0.0
        mmr_source = "none (spot)"
    elif maint_margin is not None:
        mmr_effective = maint_margin
        mmr_source = f"explicit ({maint_margin:.4f})"
    elif mmr_schedule is not None:
        from memecheck.common.mmr_tiers import step_for
        step = step_for(mmr_schedule, position_notional)
        own_list = True
        mmr_effective = step.mmr
        mmr_source = f"{venue_label} default schedule, read live ({_step_range(step)})"
    elif venue is not None or symbol is not None:
        from memecheck.common.mmr_tiers import (
            KRAKEN_SNAPSHOT_DATE,
            PLACEHOLDER_VENUES,
            kraken_copy_has,
            kraken_table,
            lookup_mmr_tier,
            step_for,
        )
        if venue_label == "kraken-futures":
            table, which = kraken_table(symbol)
            step = step_for(table, position_notional)
            own_list = kraken_copy_has(symbol)
            mmr_effective = step.mmr
            mmr_source = (
                f"kraken-futures default schedule as copied {KRAKEN_SNAPSHOT_DATE}: {which} "
                f"({_step_range(step)})"
            )
        elif venue_label in PLACEHOLDER_VENUES:
            tier = lookup_mmr_tier(venue_label, symbol, position_notional)
            mmr_effective = tier.mmr
            mmr_source = (
                f"{venue_label} placeholder tier (≤${tier.max_notional_usd:,.0f}), "
                "NOT the venue's schedule"
            )
        else:
            mmr_effective = DEFAULT_MAINT_MARGIN
            mmr_source = f"default 0.5% (venue '{venue_label}' not recognised)"
    else:
        mmr_effective = DEFAULT_MAINT_MARGIN
        mmr_source = "default 0.5%"

    # A real schedule also says how much leverage the venue allows at this size.
    if step is not None and step.initial_margin:
        cap = 1.0 / step.initial_margin
        if leverage_used > cap * (1 + 1e-9):
            who = venue_label if own_list else (
                f"the strict stand-in list (this contract's own {venue_label} list was not read)"
            )
            cap_message = (
                f"DANGER: at this size {who} asks for {step.initial_margin * 100:g}% "
                f"initial margin, which caps leverage at {cap:g}x. "
                f"{leverage_used:g}x cannot be opened."
            )
            margin_message = f"{margin_message} {cap_message}" if margin_message else cap_message

    # The margin posted is 1/L of the position. At or under the maintenance margin
    # the position is liquidated the moment it opens; the formula below would then
    # put the liquidation price on the far side of the entry.
    if not spot and 1.0 / leverage_used <= mmr_effective:
        floor_message = (
            f"DANGER: at {leverage_used:g}x the margin posted is {100.0 / leverage_used:.2f}% of "
            f"the position, not above the maintenance margin of {mmr_effective * 100:.2f}%. "
            "It would be liquidated the moment it opened: lower the leverage."
        )
        margin_message = f"{margin_message} {floor_message}" if margin_message else floor_message

    # Liquidation (isolated-margin approximation, tier-aware MMR).
    if side == "long":
        liquidation_price = entry_price * (1 - 1 / leverage_used + mmr_effective)
    else:
        liquidation_price = entry_price * (1 + 1 / leverage_used - mmr_effective)
    # Never past the entry: a posted margin at or under the maintenance margin means
    # liquidation AT the entry (a distance of zero), not beyond it.
    if side == "long":
        liquidation_price = min(max(liquidation_price, 0.0), entry_price)
    else:
        liquidation_price = max(liquidation_price, entry_price)
    liquidation_distance_pct = abs(entry_price - liquidation_price) / entry_price * 100.0

    if liquidation_distance_pct > 0:
        sl_to_liq_ratio = sl_distance_pct / liquidation_distance_pct
    else:
        sl_to_liq_ratio = float("inf")

    if spot:
        # Nothing is borrowed, so nothing can be liquidated: the "liquidation price"
        # above is zero and the stop is always inside it.
        safety_level, safety_message = "ok", None
    else:
        safety_level, safety_message = _classify_safety(
            sl_distance_pct, liquidation_distance_pct, sl_to_liq_ratio
        )
    if margin_message is not None:
        safety_level = "danger"

    if spot:
        funding_pct_8h, funding_pct_8h_next = 0.0, None

    # Costs.
    round_trip_fee = position_notional * (fee_bps / 10_000.0)
    funding_cycles = hold_hours / 8.0
    # Funding sign convention:
    #   POSITIVE funding rate = longs pay shorts
    #   NEGATIVE funding rate = shorts pay longs
    # `estimated_funding` here represents the COST TO THE TRADER (positive =
    # outflow, negative = inflow), so the sign must flip based on trade side:
    #   long:  cost = +rate * notional * cycles    (positive rate hurts long)
    #   short: cost = -rate * notional * cycles    (negative rate hurts short)
    # If the venue publishes a predicted next-cycle rate, use that for cycle
    # 1 and current for the rest. Gives a meaningfully better cost estimate
    # than holding the current rate constant.
    if funding_pct_8h_next is not None and funding_cycles >= 1:
        first_cycle_rate = funding_pct_8h_next
        remaining_cycles = funding_cycles - 1
        funding_signed = position_notional * (
            (first_cycle_rate / 100.0) * 1.0
            + (funding_pct_8h / 100.0) * remaining_cycles
        )
    else:
        funding_signed = position_notional * (funding_pct_8h / 100.0) * funding_cycles
    estimated_funding = funding_signed if side == "long" else -funding_signed

    # R-multiple TP scenarios.
    scenarios: list[TPScenario] = []
    for k in tp_multiples:
        tp_price: Optional[float]
        if side == "long":
            tp_price = entry_price + k * (entry_price - stop_price)
        else:
            tp_price = entry_price - k * (stop_price - entry_price)
            if tp_price <= 0:
                tp_price = None  # a short cannot gain more than the whole entry price
        gross = k * dollar_risk
        net = gross - round_trip_fee - estimated_funding
        scenarios.append(
            TPScenario(r=k, price=tp_price, gross_pnl_usd=gross, net_pnl_usd=net)
        )

    plan = PositionPlan(
        account_usd=account_usd,
        risk_pct=risk_pct,
        entry_price=entry_price,
        stop_price=stop_price,
        leverage_requested=leverage,
        fee_bps=fee_bps,
        funding_pct_8h=funding_pct_8h,
        funding_pct_8h_next=funding_pct_8h_next,
        hold_hours=hold_hours,
        maint_margin=mmr_effective,
        maint_margin_source=mmr_source,
        venue=venue,
        symbol=symbol,
        side=side,
        dollar_risk_usd=dollar_risk,
        sl_distance_pct=sl_distance_pct,
        position_notional_usd=position_notional,
        quantity=quantity,
        leverage_used=leverage_used,
        margin_required_usd=margin_required,
        liquidation_price=liquidation_price,
        liquidation_distance_pct=liquidation_distance_pct,
        sl_to_liq_ratio=sl_to_liq_ratio,
        safety_level=safety_level,
        safety_message=safety_message,
        round_trip_fee_usd=round_trip_fee,
        estimated_funding_usd=estimated_funding,
        tp_scenarios=scenarios,
        spot=spot,
        margin_message=margin_message,
        maint_margin_from_venue_schedule=own_list,
    )
    unbounded = _not_finite(plan)
    if unbounded:
        raise ValueError(
            "these numbers are beyond what can be planned with "
            f"({unbounded.replace('_', ' ')} did not come out as a finite number)"
        )
    return plan


def _step_range(step: Any) -> str:
    """'step up to $1,000,000' / 'top step', for the line that says where the MMR came from."""
    if step.max_notional_usd == float("inf"):
        return "top step"
    return f"step up to ${step.max_notional_usd:,.0f}"


def _classify_safety(
    sl_pct: float, liq_pct: float, ratio: float
) -> tuple[str, Optional[str]]:
    if ratio >= _LIQ_RATIO_DANGER:
        msg = (
            f"DANGER: stop ({sl_pct:.2f}%) is at or beyond liquidation "
            f"({liq_pct:.2f}%). The stop will not protect you — the position "
            "will liquidate first. Reduce leverage or move stop closer."
        )
        return "danger", msg
    if ratio >= _LIQ_RATIO_WARN:
        msg = (
            f"WARNING: stop ({sl_pct:.2f}%) is {ratio*100:.0f}% of the way to "
            f"liquidation ({liq_pct:.2f}%). A fast wick could fill the stop "
            "below your liquidation price. Consider lower leverage or wider stop."
        )
        return "warn", msg
    return "ok", None


# ----------------------------- formatting --------------------------------


def _fmt_usd(x: float) -> str:
    if abs(x) >= 1_000_000:
        return f"${x/1_000_000:.2f}M"
    if abs(x) >= 1_000:
        return f"${x:,.2f}"
    return f"${x:,.2f}"


def _fmt_price(x: float) -> str:
    if x >= 1000:
        return f"${x:,.2f}"
    if x >= 1:
        return f"${x:.4f}"
    if x >= 0.01:
        return f"${x:.6f}"
    return f"${x:.4g}"


def format_plan(p: PositionPlan) -> str:
    lines: list[str] = []
    lines.append("=== TRADE PLAN ===")
    side_label = "LONG" if p.side == "long" else "SHORT"
    if p.spot:
        side_label = "BUY (spot, no leverage)"
    lines.append(f"  Side:       {side_label}")
    lines.append(f"  Entry:      {_fmt_price(p.entry_price)}")
    sl_sign = "-" if p.side == "long" else "+"
    lines.append(
        f"  Stop:       {_fmt_price(p.stop_price)}   "
        f"({sl_sign}{p.sl_distance_pct:.2f}% from entry)"
    )
    lines.append(f"  Account:    {_fmt_usd(p.account_usd)}")
    lines.append(
        f"  Risk:       {p.risk_pct:.2f}%   ({_fmt_usd(p.dollar_risk_usd)})"
    )
    lines.append("")
    lines.append("=== SIZE ===")
    lines.append(f"  Position notional:  {_fmt_usd(p.position_notional_usd)}")
    lines.append(f"  Quantity:           {p.quantity:,.6g} tokens")
    leverage_note = ""
    if p.leverage_requested is None:
        leverage_note = "  (minimum to fit position)"
    if p.spot:
        lines.append(
            f"  Share of account:   {p.position_notional_usd / p.account_usd * 100:.1f}%"
        )
        lines.append("")
        lines.append("=== NO LEVERAGE ===")
        lines.append("  A spot purchase: nothing is borrowed, so nothing can be")
        lines.append("  liquidated and no funding is paid.")
        lines.append("")
        lines.append("=== COSTS (estimated) ===")
        lines.append(
            f"  Swap fees, in + out: {_fmt_usd(p.round_trip_fee_usd)}   "
            f"({p.fee_bps} bps of the position; the DEX's usual fee, twice)"
        )
    else:
        lines.append(f"  Leverage:           {p.leverage_used:.2f}x{leverage_note}")
        lines.append(f"  Margin required:    {_fmt_usd(p.margin_required_usd)}")
        if p.margin_message:
            lines.append(f"  ⛔ {p.margin_message}")
        lines.append("")
        lines.append("=== LIQUIDATION SAFETY ===")
        liq_sign = "-" if p.side == "long" else "+"
        lines.append(
            f"  Liquidation price:  {_fmt_price(p.liquidation_price)}   "
            f"({liq_sign}{p.liquidation_distance_pct:.2f}% from entry)"
        )
        lines.append(
            f"  MMR used:           {p.maint_margin*100:.2f}%   "
            f"({p.maint_margin_source})"
        )
        lines.append(
            f"  Stop / Liq ratio:   {p.sl_to_liq_ratio:.2f}   "
            f"(want ≤ 0.70 for safety)"
        )
        if p.safety_message:
            tag = "⛔" if "DANGER" in p.safety_message else "⚠"
            lines.append(f"  {tag} {p.safety_message}")
        else:
            lines.append("  ✓ stop is comfortably inside liquidation distance.")
        lines.append("")
        lines.append("=== COSTS (estimated) ===")
        lines.append(
            f"  Round-trip fee:     {_fmt_usd(p.round_trip_fee_usd)}   "
            f"({p.fee_bps} bps)"
        )
        funding_extra = ""
        if p.funding_pct_8h_next is not None:
            funding_extra = (
                f" (cycle-1 uses {p.funding_pct_8h_next:+.3f}% predicted, "
                f"then {p.funding_pct_8h:+.3f}%)"
            )
        lines.append(
            f"  Funding ({p.hold_hours:.0f}h hold):  {_fmt_usd(p.estimated_funding_usd)}   "
            f"({p.funding_pct_8h:+.3f}% / 8h){funding_extra}"
        )
    lines.append("")
    lines.append("=== R-MULTIPLE TAKE-PROFIT SCENARIOS ===")
    for s in p.tp_scenarios:
        if s.price is None:
            lines.append(
                f"  {s.r:>4.1f}R  not reachable: the price would have to fall to zero or below"
            )
            continue
        lines.append(
            f"  {s.r:>4.1f}R  exit {_fmt_price(s.price)}   "
            f"gross {_fmt_usd(s.gross_pnl_usd)}   "
            f"net   {_fmt_usd(s.net_pnl_usd)}"
        )
    lines.append("")
    lines.append("=== REMINDERS ===")
    if p.spot:
        lines.append(
            "  - Net P&L is gross minus the DEX's usual swap fee on the way in and out."
        )
        lines.append(
            "  - Not modeled: the price impact of your own buy and sell (see the"
        )
        lines.append(
            "    exit-liquidity simulator above), network fees, token transfer taxes."
        )
        lines.append(
            "  - A stop on a DEX is not an order. Nothing sells for you at the stop"
        )
        lines.append(
            "    price unless you place a trigger order or sell by hand, and in a"
        )
        lines.append(
            "    thin pool the sale itself moves the price below the stop."
        )
        return "\n".join(lines)
    lines.append(
        "  - Net P&L is gross minus modeled fees and funding only."
    )
    not_modeled = "  - Not modeled: fill slippage, stop-hunt wicks, ADL events"
    if p.maint_margin_from_venue_schedule:
        # the venue's own list was used, so margin that rises with size is modeled
        lines.append(not_modeled + ".")
    else:
        lines.append(not_modeled + ",")
        lines.append(
            "    tiered maintenance margin on large positions."
        )
    lines.append(
        "  - Always set TP and SL as a SINGLE OCO bracket with reduce-only"
    )
    lines.append(
        "    flags and MARK-price triggers. Never enter without a stop attached."
    )
    return "\n".join(lines)


def plan_to_dict(p: PositionPlan) -> dict[str, Any]:
    return {
        "inputs": {
            "account_usd": p.account_usd,
            "risk_pct": p.risk_pct,
            "entry_price": p.entry_price,
            "stop_price": p.stop_price,
            "leverage_requested": p.leverage_requested,
            "fee_bps": p.fee_bps,
            "funding_pct_8h": p.funding_pct_8h,
            "funding_pct_8h_next": p.funding_pct_8h_next,
            "hold_hours": p.hold_hours,
            "maint_margin": p.maint_margin,
            "maint_margin_source": p.maint_margin_source,
            "venue": p.venue,
            "symbol": p.symbol,
        },
        "side": p.side,
        "spot": p.spot,
        "risk": {
            "dollar_risk_usd": p.dollar_risk_usd,
            "sl_distance_pct": p.sl_distance_pct,
        },
        "size": {
            "position_notional_usd": p.position_notional_usd,
            "quantity": p.quantity,
            "leverage_used": p.leverage_used,
            "margin_required_usd": p.margin_required_usd,
            "margin_message": p.margin_message,
            "maint_margin_from_venue_schedule": p.maint_margin_from_venue_schedule,
        },
        "liquidation": {
            "price": p.liquidation_price,
            "distance_pct": p.liquidation_distance_pct,
            "sl_to_liq_ratio": p.sl_to_liq_ratio,
            "safety_level": p.safety_level,
            "safety_message": p.safety_message,
        },
        "costs": {
            "round_trip_fee_usd": p.round_trip_fee_usd,
            "estimated_funding_usd": p.estimated_funding_usd,
        },
        "tp_scenarios": [
            {
                "r": s.r,
                "price": s.price,
                "reachable": s.price is not None,
                "gross_pnl_usd": s.gross_pnl_usd,
                "net_pnl_usd": s.net_pnl_usd,
            }
            for s in p.tp_scenarios
        ],
    }
