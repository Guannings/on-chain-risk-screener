"""Analyzers — pure functions over raw source payloads.

Each analyzer takes whatever the source client returned and emits
(flags, notes, metrics). metrics is a stable-key dict suitable for JSON
output and downstream consumers (the monitor will read these too).

Every metrics dict carries `not_checked`: the checks this analyzer could not
run, because the source did not answer or its answer lacked the field the
check reads. A check that did not run raises no flag, so the scanner cannot
call a token clean on its account; `make_verdict` turns a flag-free scan with
anything in `not_checked` into INCOMPLETE.

The payloads are untrusted JSON. Figures are parsed before use and
every nested block through `obj()`, so a string where a number was expected,
or a list where an object was, ends up as "not reported" and not as a crash.

Nothing 0.7.2 flagged may go unflagged here, on any answer, however malformed.
So where 0.7.2's reading of an odd value raised a flag, that reading is kept:

  * a figure too large to hold ("1e999") is a huge figure;
  * true/false where a figure belongs is 1/0 (and is also listed as not
    checked, since a figure it is not);
  * a field that should hold true/false counts as a yes unless it is false,
    null, zero or empty. `isHoneypot: "false"` (the text) is therefore a yes,
    as it was: for a trap check, an answer that is not a plain no is not a no.

Each analyzer fills its flags, notes and metrics as it goes and is wrapped so
that, if a part of an answer still cannot be read, what was found up to that
point is kept: a honeypot verdict is not lost because the tax figure after it
was junk. The most serious check of each analyzer comes first for that reason.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from memecheck.common.format import (
    as_float, booleans_as_figures, exceeds, fmt_num, fmt_usd, measure, number, obj, pct, raw_measure,
    raw_number, total,
)
from memecheck.common.format import ratio as divided
from memecheck.common.sources import _liq_of  # noqa: F401 — re-exported for older imports
from memecheck.common.verdict import (
    DEAD_VOL_LIQ_RATIO,
    DEAD_VOL_LIQ_TRUST_CEILING,
    INSIDER_CONCENTRATION_PCT,
    LOW_LIQ_MC_RATIO,
    LP_LOCKED_FLOOR_PCT,
    NEW_TOKEN_HOURS,
    SELL_PRESSURE_RATIO,
    SELL_TAX_CEILING_PCT,
    THIN_LIQ_USD,
    TOP10_CONCENTRATION_PCT,
    WASH_VOL_LIQ_RATIO,
)

_number = number   # older name, kept for anything that imported it

# The keys under which each source gives a figure. A true/false found under one of
# them is read as 1 or 0 (see `measure`) and reported as a check that did not run.
_DEX_FIGURES = frozenset({"usd", "h24", "buys", "sells", "marketCap", "fdv", "pairCreatedAt"})
_RUGCHECK_FIGURES = frozenset(
    {"lpLockedPct", "lpLockedUSD", "baseUSD", "quoteUSD", "pct", "totalMarketLiquidity"}
)
_HONEYPOT_FIGURES = frozenset({"buyTax", "sellTax"})


# A dollar figure at or above this is not a reading of any market.
_BEYOND_ANY_MARKET: float = 1e15


def _note_booleans(payload: Any, keys: frozenset, not_checked: list[str]) -> None:
    n = booleans_as_figures(payload, keys)
    if n:
        not_checked.append(
            f"{n} figure{'s' if n != 1 else ''} given as true/false instead of a number (read as 1 or 0)"
        )


def unreadable(what: str, e: Exception) -> str:
    """The `not_checked` entry for an answer that stopped being readable part-way."""
    return f"the rest of {what} — the answer could not be read ({type(e).__name__})"


def _reported(pairs: list[dict[str, Any]], block: str, key: str) -> list[Any]:
    """The values of pair[block][key] across the pools that report one, as given (see `raw_number`)."""
    values = (raw_number(obj(p.get(block)).get(key)) for p in pairs)
    return [v for v in values if v is not None]


def _txn_count(pair: dict[str, Any], side: str) -> Any:
    """The pool's 24-hour count of buys or sells as given, or None when it reports none."""
    return raw_number(obj(obj(pair.get("txns")).get("h24")).get(side))


def _age_hours(pairs: list[dict[str, Any]]) -> Optional[float]:
    """Hours since the earliest pool was created, from the pools that say when."""
    created: list[float] = []
    for p in pairs:
        ms = measure(p.get("pairCreatedAt"))
        if ms is not None and ms > 0:
            created.append(ms)
    if not created:
        return None
    try:
        born = datetime.fromtimestamp(min(created) / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return (datetime.now(timezone.utc) - born).total_seconds() / 3600


def analyze_dexscreener(
    primary: dict[str, Any], pairs: list[dict[str, Any]]
) -> tuple[list[str], list[str], dict[str, Any]]:
    """Return (flags, notes, metrics). metrics is a structured dict for --json."""
    flags: list[str] = []
    notes: list[str] = []
    not_checked: list[str] = []
    metrics: dict[str, Any] = {
        "chain": None, "dex": None, "base_symbol": None, "quote_symbol": None,
        "pool_count": 0, "pools_reporting_liquidity": 0, "liquidity_usd": None,
        "market_cap_usd": None, "volume_24h_usd": None, "buys_24h": 0, "sells_24h": 0,
        "age_hours": None, "liq_mc_ratio": None, "vol_liq_ratio": None,
        "not_checked": not_checked,
    }
    try:
        _market(primary, pairs, flags, notes, metrics, not_checked)
    except Exception as e:  # noqa: BLE001
        not_checked.append(unreadable("the market data", e))
    _note_booleans(pairs, _DEX_FIGURES, not_checked)
    return flags, notes, metrics


def _market(
    primary: dict[str, Any], pairs: list[dict[str, Any]],
    flags: list[str], notes: list[str], metrics: dict[str, Any], not_checked: list[str],
) -> None:
    pairs = [p for p in pairs if isinstance(p, dict)]

    # ----- aggregate across every pool on this chain -----
    # A figure no pool reports is unknown (None). A figure reported as zero is zero:
    # a drained pool has $0 of liquidity, which is the thinnest there is.
    liq_reported = _reported(pairs, "liquidity", "usd")
    vol_reported = _reported(pairs, "volume", "h24")
    # The totals as 0.7.2's arithmetic gave them (see `total`): whole numbers when
    # every pool's figure was one. The ratios are worked out on these; the floats
    # of them are for the comparisons with a threshold and for showing.
    liq_sum = total(liq_reported) if liq_reported else None
    vol_sum = total(vol_reported) if vol_reported else None
    raw_liq = as_float(liq_sum) if liq_sum is not None else None
    raw_vol = as_float(vol_sum) if vol_sum is not None else None
    # Each side is summed over every pool that gives it, as it always was. A pool
    # that gives its sells and no readable buys therefore adds to the sells only:
    # the count that cannot be read is not assumed to balance the one that can.
    counts = [(_txn_count(p, "buys"), _txn_count(p, "sells")) for p in pairs]
    counted = [(b, s) for b, s in counts if b is not None or s is not None]
    one_sided = sum(1 for b, s in counted if b is None or s is None)
    buys_read = total(b for b, _s in counted if b is not None)
    sells_read = total(s for _b, s in counted if s is not None)
    # The sums are compared as read (whole numbers exactly). Only the counts shown
    # in the report are limited and cut to whole numbers.
    buys, sells = int(measure(as_float(buys_read)) or 0), int(measure(as_float(sells_read)) or 0)
    if number(as_float(buys_read)) is None or number(as_float(sells_read)) is None:
        not_checked.append("buy/sell balance (non-finite transaction count)")
    # market cap is token-level: take it from the deepest pool that reports one
    caps_reported = [raw_measure(p.get(key)) for p in pairs for key in ("marketCap", "fdv")]
    cap_given = next(
        (m for m in (raw_number(p.get("marketCap")) or raw_number(p.get("fdv")) for p in pairs) if m),
        None,
    )
    raw_cap = as_float(cap_given) if cap_given is not None else None
    # The ratios are worked out on the figures as given (whole numbers are divided
    # exactly, as they were), before any figure is limited for display and JSON.
    liq, vol24, mcap = measure(raw_liq), measure(raw_vol), measure(raw_cap)
    liq_mc = measure(divided(liq_sum, cap_given)) if raw_liq and raw_cap and raw_cap > 0 else None
    vol_liq = measure(divided(vol_sum, liq_sum)) if raw_liq and raw_vol is not None else None
    # A dollar figure beyond any market (10**400, 1e999) still takes part in the
    # comparisons above and below, as it did in 0.7.2, where it made a pool look
    # bottomless. It is not a figure a check can be said to have run on. Every
    # figure a pool reports is looked at, not only the totals: plus and minus
    # 1e999 in two pools add up to nothing readable, and are still two such figures.
    for what, figures in (("liquidity size", liq_reported), ("market cap", caps_reported),
                          ("24h volume", vol_reported)):
        if any(f is not None and abs(as_float(f)) >= _BEYOND_ANY_MARKET for f in figures):
            not_checked.append(f"{what} (a figure reported is not one a market has)")
    if liq and mcap and mcap > 0 and liq_mc is None:
        not_checked.append("liquidity against market cap (indeterminate ratio)")
    if liq and vol24 is not None and vol_liq is None:
        not_checked.append("trading volume against liquidity (indeterminate ratio)")
    # true age = earliest pool creation across all pools
    age_hours = _age_hours(pairs)

    metrics.update({
        "chain": primary.get("chainId"),
        "dex": primary.get("dexId"),
        "base_symbol": obj(primary.get("baseToken")).get("symbol"),
        "quote_symbol": obj(primary.get("quoteToken")).get("symbol"),
        "pool_count": len(pairs),
        "pools_reporting_liquidity": len(liq_reported),
        "liquidity_usd": liq,
        "market_cap_usd": mcap,
        "volume_24h_usd": vol24,
        "buys_24h": buys,
        "sells_24h": sells,
        "age_hours": age_hours,
        "liq_mc_ratio": liq_mc,
        "vol_liq_ratio": vol_liq,
    })

    notes.append(
        f"Primary pool: {metrics['base_symbol'] or '?'}/{metrics['quote_symbol'] or '?'} on "
        f"{metrics['chain'] or '?'} via {metrics['dex'] or '?'}  "
        f"(aggregated over {len(pairs)} pool{'s' if len(pairs)!=1 else ''})"
    )
    notes.append(f"Liquidity: {fmt_usd(liq)}   MC/FDV: {fmt_usd(mcap)}   24h vol: {fmt_usd(vol24)}")
    if liq is None:
        notes.append(
            "No pool reports a liquidity figure (usual for bonding-curve pools): "
            "the size of the liquidity was not checked."
        )
        not_checked.append("liquidity size (no pool reports a figure)")
    elif len(liq_reported) < len(pairs):
        missing = len(pairs) - len(liq_reported)
        notes.append(
            f"{missing} of {len(pairs)} pools report no liquidity figure; the total covers the rest."
        )

    # age
    if age_hours is not None:
        notes.append(f"Age: {age_hours/24:.1f} days ({age_hours:.0f}h, earliest pool)")
        if age_hours < NEW_TOKEN_HOURS:
            flags.append("Less than 24h old — peak rug window, near-zero track record.")
    else:
        notes.append("Age: unknown")
        not_checked.append("age (no pool creation time reported)")

    # liquidity floor
    if liq is not None and liq < THIN_LIQ_USD:
        flags.append(f"Thin liquidity ({fmt_usd(liq)}) — you ARE the slippage on the way out.")

    # liquidity vs market cap
    if metrics["liq_mc_ratio"] is not None:
        ratio = metrics["liq_mc_ratio"]
        notes.append(f"Liq / MC ratio: {fmt_num(ratio, '.3f')}")
        if ratio < LOW_LIQ_MC_RATIO:
            flags.append(
                f"Liq/MC ratio {fmt_num(ratio, '.3f')} is very low — tiny float holding up a big 'valuation'."
            )
    elif liq is not None and not (mcap and mcap > 0):
        not_checked.append("liquidity against market cap (no market cap reported)")

    # wash-trade / activity proxy
    if metrics["vol_liq_ratio"] is not None:
        vr = metrics["vol_liq_ratio"]
        notes.append(f"24h vol / liq: {fmt_num(vr, '.2f')}x")
        if vr > WASH_VOL_LIQ_RATIO:
            flags.append(f"Volume is {fmt_num(vr, '.0f')}x liquidity — possible wash trading / bot churn.")
        elif vr < DEAD_VOL_LIQ_RATIO and (liq or 0) < DEAD_VOL_LIQ_TRUST_CEILING:
            flags.append("Total volume is negligible vs liquidity — interest looks dead.")
        elif vr < DEAD_VOL_LIQ_RATIO:
            notes.append(
                "Low reported vol/liq, but DexScreener's token endpoint can under-count "
                "volume on large multi-pool tokens — eyeball the chart before trusting this."
            )
    elif liq is not None and vol24 is None:
        not_checked.append("trading volume against liquidity (no volume reported)")
    if vol24 is not None and len(vol_reported) < len(pairs):
        notes.append(
            f"{len(pairs) - len(vol_reported)} of {len(pairs)} pools report no 24h volume; "
            "the total covers the rest."
        )

    # buy/sell pressure. Sells with no buys at all are the extreme of the same thing
    # (up to 0.7.2 a count of zero buys switched the check off).
    if not counted:
        not_checked.append("buy/sell balance (no transaction counts reported)")
    else:
        if len(counted) < len(pairs):
            notes.append(
                f"{len(pairs) - len(counted)} of {len(pairs)} pools report no transaction counts; "
                "the balance covers the rest."
            )
        if one_sided:
            notes.append(
                f"{one_sided} pool{'s' if one_sided != 1 else ''} gave only one of the two counts; "
                "the other was taken as nothing."
            )
        pressure = False
        if buys_read or sells_read:
            notes.append(f"24h txns: {fmt_num(buys, 'd')} buys / {fmt_num(sells, 'd')} sells")
            # compared as read: 15.9 sells against 10 buys is over the ratio, 15 is not
            pressure = exceeds(sells_read, buys_read, SELL_PRESSURE_RATIO)
            if pressure:
                flags.append("Sells heavily outpacing buys — distribution underway.")
        if one_sided and not pressure:
            # With a count missing, "no sell pressure" has not been established.
            not_checked.append(
                f"buy/sell balance ({one_sided} pool{'s' if one_sided != 1 else ''} gave only one of the two counts)"
            )


def dexscreener_not_run(reason: Optional[str]) -> dict[str, Any]:
    """The `sources.dexscreener` block for a lookup that found no pool."""
    return {
        "error": reason or "no pool found",
        "not_checked": [f"market data — {reason or 'no pool found'}"],
    }


# ----------------------------- RugCheck -----------------------------------

# Risk levels RugCheck is known to send that count as a flag, and the one that is
# only information. Any other level is something this scan does not know how to
# read: it is shown and listed as not checked, so it cannot pass unseen.
_RISK_LEVELS_FLAGGED = ("danger", "warn", "warning")
_RISK_LEVELS_INFO = ("info", "")


def _markets(rep: dict[str, Any]) -> list[dict[str, Any]]:
    markets = rep.get("markets")
    return [m for m in markets if isinstance(m, dict)] if isinstance(markets, list) else []


def lp_locked_pct(rep: dict[str, Any]) -> tuple[Optional[float], int]:
    """Share of the pooled liquidity that RugCheck counts as locked or burned.

    Returns (percent, number of pools it is taken over). Across several pools it is
    the locked dollars over the pooled dollars, which is the figure RugCheck's own
    summary carries as `lpLockedPct` (compared on four tokens, 2026-12-28, equal to
    four decimals). Reading one pool's figure instead can say 100% for a token whose
    pooled liquidity is 38% locked.

    Falls back to the first pool's own percentage when the report gives no dollar
    figures, then to the summary's `lpLockedPct`, then to (None, 0).
    """
    markets = _markets(rep)
    locked = pooled = 0.0
    counted = 0
    for m in markets:
        lp = obj(m.get("lp"))
        base_usd, quote_usd = measure(lp.get("baseUSD")), measure(lp.get("quoteUSD"))
        if base_usd is None or quote_usd is None:
            continue
        pooled += base_usd + quote_usd
        locked += measure(lp.get("lpLockedUSD")) or 0.0
        counted += 1
    if counted and pooled > 0:
        return min(100.0, 100.0 * locked / pooled), counted
    for m in markets:
        value = measure(obj(m.get("lp")).get("lpLockedPct"))
        if value is not None:
            return value, 1
    value = measure(rep.get("lpLockedPct"))
    if value is not None:
        return value, 0
    return None, 0


def deepest_pool_locked_pct(rep: dict[str, Any]) -> Optional[float]:
    """The locked share of the first pool in RugCheck's list that states one.

    RugCheck lists the largest pool first. This is the figure the scan read up to
    0.7.2, on its own. It is still read, always, next to the share of all pooled
    liquidity, so that every token flagged then is flagged now.
    """
    for m in _markets(rep):
        value = measure(obj(m.get("lp")).get("lpLockedPct"))
        if value is not None:
            return value
    return None


def _share(x: Any) -> Optional[float]:
    """A holder's share of the supply. A negative figure is not one: it would hide
    the shares around it in the sum."""
    value = measure(x)
    return value if value is not None and value >= 0 else None


def _authority(rep: dict[str, Any], key: str) -> tuple[bool, Any]:
    """(reported, value) for `mintAuthority` / `freezeAuthority`.

    The full report carries each twice: in its `token` block and at the top level.
    The summary RugCheck is asked for when the full report fails carries neither.
    A key that is absent is unknown, and unknown is not "revoked".
    """
    tok = obj(rep.get("token"))
    if key in tok:
        return True, tok.get(key)
    if key in rep:
        return True, rep.get(key)
    return False, None


def analyze_rugcheck(rep: dict[str, Any]) -> tuple[list[str], list[str], dict[str, Any]]:
    flags: list[str] = []
    notes: list[str] = []
    not_checked: list[str] = []
    metrics: dict[str, Any] = {
        "score": None,
        "rugged": None,
        "mint_authority": None,
        "freeze_authority": None,
        "authorities_reported": False,
        "lp_locked_pct": None,
        "lp_pools_counted": 0,
        "lp_locked_deepest_pool_pct": None,
        "top10_pct": None,
        "insider_pct": None,
        "total_market_liquidity_usd": None,
        "available": True,
        "not_checked": not_checked,
    }
    if not rep or not isinstance(rep, dict) or "_error" in rep:
        notes.append("RugCheck: unavailable.")
        metrics["available"] = False
        not_checked.append(
            "contract and holders — RugCheck did not answer "
            "(mint/freeze authority, LP lock, holder concentration)"
        )
        return flags, notes, metrics
    try:
        _contract_and_holders(rep, flags, notes, metrics, not_checked)
    except Exception as e:  # noqa: BLE001
        not_checked.append(unreadable("RugCheck's answer", e))
    _note_booleans(rep, _RUGCHECK_FIGURES, not_checked)
    return flags, notes, metrics


def _contract_and_holders(
    rep: dict[str, Any], flags: list[str], notes: list[str],
    metrics: dict[str, Any], not_checked: list[str],
) -> None:
    # RugCheck's own word on the token comes first: whatever else can or cannot be
    # read, a token it calls rugged is flagged. Anything but a plain no is a yes.
    rugged = rep.get("rugged")
    metrics["rugged"] = rugged if isinstance(rugged, bool) else (True if rugged else None)
    if rugged:
        flags.append("RugCheck marks this token as rugged.")

    score = rep.get("score_normalised", rep.get("score"))
    metrics["score"] = score
    if score is not None:
        notes.append(f"RugCheck score: {score} (lower = safer on the normalised scale)")
    metrics["total_market_liquidity_usd"] = measure(rep.get("totalMarketLiquidity"))

    # Authorities.
    mint_reported, mint_auth = _authority(rep, "mintAuthority")
    freeze_reported, freeze_auth = _authority(rep, "freezeAuthority")
    metrics["mint_authority"] = mint_auth
    metrics["freeze_authority"] = freeze_auth
    metrics["authorities_reported"] = mint_reported and freeze_reported
    if not mint_reported and not freeze_reported:
        notes.append("Mint / freeze authority: not in RugCheck's answer (summary only).")
        not_checked.append("mint and freeze authority (RugCheck sent its summary only)")
    else:
        if not mint_reported:
            notes.append("Mint authority: not in RugCheck's answer")
            not_checked.append("mint authority (not in RugCheck's answer)")
        elif mint_auth:
            flags.append("Mint authority NOT revoked — dev can print more supply at will.")
        else:
            notes.append("Mint authority: revoked")
        if not freeze_reported:
            notes.append("Freeze authority: not in RugCheck's answer")
            not_checked.append("freeze authority (not in RugCheck's answer)")
        elif freeze_auth:
            flags.append("Freeze authority active — your wallet/sells can be frozen.")
        else:
            notes.append("Freeze authority: revoked")

    # LP locked / burned.
    # Two readings, one flag: the share of all pooled liquidity that is locked, and
    # the first pool's own stated share, which is what 0.7.2 read. Either under the
    # floor raises the flag, so every token flagged then is flagged now, and so is
    # one whose largest pool is locked while most of its liquidity is not.
    markets = _markets(rep)
    listed = rep.get("markets")
    pools_listed = len(listed) if isinstance(listed, list) else 0
    lp_locked, pools_counted = lp_locked_pct(rep)
    first_stated = deepest_pool_locked_pct(rep)
    metrics["lp_locked_pct"] = lp_locked
    metrics["lp_pools_counted"] = pools_counted
    metrics["lp_locked_deepest_pool_pct"] = first_stated
    if lp_locked is not None:
        differs = first_stated is not None and abs(first_stated - lp_locked) > 0.05
        over = f" of pooled liquidity, {pools_counted} pools" if pools_counted > 1 else ""
        if first_stated is not None and (pools_counted > 1 or differs):
            over += f"; deepest pool {pct(first_stated)}"
        notes.append(f"LP locked/burned: {pct(lp_locked)}{over}")
        left_out = pools_listed - pools_counted
        if pools_counted and left_out > 0:
            notes.append(
                f"{left_out} of {pools_listed} pools give no dollar figures and are left out of that share."
            )
        if lp_locked < LP_LOCKED_FLOOR_PCT:
            flags.append(f"Only {pct(lp_locked)} of LP locked — the rest can be pulled.")
        elif first_stated is not None and first_stated < LP_LOCKED_FLOOR_PCT:
            flags.append(
                f"Only {pct(first_stated)} of the deepest pool's LP is locked — it can be pulled "
                f"({pct(lp_locked)} of all pooled liquidity is locked)."
            )
    else:
        notes.append("LP locked/burned: not reported")
        not_checked.append("LP lock (RugCheck lists no pool for it)")

    # top holder concentration. A holder whose share cannot be read counts as nothing
    # in the sum, so the sum is a floor: it can raise the flag, and when it does not,
    # the check has not really run.
    holders_raw = rep.get("topHolders")
    holders = holders_raw if isinstance(holders_raw, list) else []
    # (share, insider) per holder. An entry that is not an object has no readable
    # share. The insider mark counts unless it is a plain no, as it always did.
    shares = [
        (_share(h.get("pct")), bool(h.get("insider"))) if isinstance(h, dict) else (None, False)
        for h in holders
    ]
    if any(share is not None for share, _insider in shares):
        top = shares[:10]
        unread = sum(1 for share, _insider in top if share is None)
        top10 = sum(share for share, _insider in top if share is not None)
        metrics["top10_pct"] = top10
        at_least = "at least " if unread else ""
        notes.append(f"Top 10 holders: {at_least}{fmt_num(top10, '.1f')}% of supply")
        if top10 > TOP10_CONCENTRATION_PCT:
            flags.append(f"Top 10 wallets hold {fmt_num(top10, '.0f')}% — one coordinated dump ends it.")
        elif unread:
            not_checked.append(
                f"holder concentration ({unread} of the top {len(top)} holders have no readable share)"
            )
        insiders = sum(share for share, insider in shares if insider and share is not None)
        metrics["insider_pct"] = insiders
        if insiders > INSIDER_CONCENTRATION_PCT:
            flags.append(f"Flagged insider wallets hold ~{fmt_num(insiders, '.0f')}%.")
    else:
        notes.append("Top holders: not reported")
        not_checked.append("holder concentration (no holder list in RugCheck's answer)")

    # explicit risks. Each one is a flag, including one that restates a check above
    # ("Top 10 holders high ownership" next to this scan's own top-10 flag). The
    # verdict counts flags, so such a fact weighs double. That is how the count has
    # always worked and the HARD PASS threshold was set with it; counting it once
    # would turn some HARD PASS verdicts into RISKY, which is not a correction.
    risks = rep.get("risks")
    unread_risks = 0
    for r in risks if isinstance(risks, list) else []:
        if not isinstance(r, dict):
            unread_risks += 1
            continue
        level = str(r.get("level") or "").strip().lower()
        text = f"RugCheck risk: {r.get('name','?')} — {r.get('description','')}".strip()
        if level in _RISK_LEVELS_FLAGGED:
            flags.append(text)
        elif level not in _RISK_LEVELS_INFO:
            notes.append(f"{text} (level '{level}')")
            not_checked.append(f"a RugCheck risk of a level this scan does not know ('{level}')")
    if unread_risks:
        not_checked.append(
            f"{unread_risks} entr{'ies' if unread_risks != 1 else 'y'} in RugCheck's risk list "
            "that could not be read"
        )
    if risks is not None and not isinstance(risks, list):
        not_checked.append("RugCheck's risk list (not a list in its answer)")


# ----------------------------- honeypot.is --------------------------------


def _classify_honeypot_error(hp: dict[str, Any]) -> str:
    """Classify why honeypot.is gave us no usable answer.

    Returns a short human-readable label. The raw upstream message is
    inspected for known signals (unsupported chain, HTTP 429, 5xx, timeout,
    missing pair, API-body `error` field) and bucketed; anything else falls
    through to a truncated copy of the raw message.
    """
    if not hp:
        return "no response"
    raw = hp.get("_error") or hp.get("error") or ""
    s = str(raw).lower()
    if "invalid chain" in s:
        return "it does not cover this chain (it answers for Ethereum, BSC and Base)"
    if "http 429" in s or "rate limit" in s or "rate-limit" in s or "too many requests" in s:
        return "rate-limited (try again in a minute)"
    if "timeout" in s or "timed out" in s:
        return "request timed out"
    if "http 5" in s:
        return "service error (honeypot.is returned 5xx)"
    if "pair" in s and "not" in s:
        return "no liquidity pair found"
    if "http 4" in s:
        # 400/404 from this endpoint usually means: no LP for the token, or the
        # token isn't indexed yet. (An unsupported chain is caught above.)
        return "no liquidity pair found, or token not indexed yet"
    if raw:
        return str(raw)[:120]
    return "unknown error"


def honeypot_not_run(reason: str) -> tuple[list[str], list[str], dict[str, Any]]:
    """(flags, notes, metrics) for a contract check that was not attempted."""
    metrics: dict[str, Any] = {
        "is_honeypot": None,
        "buy_tax_pct": None,
        "sell_tax_pct": None,
        "open_source": None,
        "available": False,
        "error_reason": reason,
        "not_checked": [f"contract (honeypot, sell tax, source) — {reason}"],
    }
    return [], [f"honeypot.is: not asked ({reason})."], metrics


def analyze_honeypot(hp: dict[str, Any]) -> tuple[list[str], list[str], dict[str, Any]]:
    flags: list[str] = []
    notes: list[str] = []
    not_checked: list[str] = []
    metrics: dict[str, Any] = {
        "is_honeypot": None,
        "buy_tax_pct": None,
        "sell_tax_pct": None,
        "open_source": None,
        "available": True,
        "error_reason": None,
        "not_checked": not_checked,
    }
    # A valid honeypot.is response always carries `honeypotResult`. Anything
    # missing it is treated as unavailable and we classify why.
    if not hp or not isinstance(hp, dict) or "_error" in hp or "honeypotResult" not in hp:
        reason = _classify_honeypot_error(hp if isinstance(hp, dict) else {})
        notes.append(f"honeypot.is: unavailable ({reason}).")
        metrics["available"] = False
        metrics["error_reason"] = reason
        not_checked.append(f"contract (honeypot, sell tax, source) — honeypot.is: {reason}")
        return flags, notes, metrics
    try:
        _contract(hp, flags, notes, metrics, not_checked)
    except Exception as e:  # noqa: BLE001
        not_checked.append(unreadable("honeypot.is's answer", e))
    _note_booleans(hp, _HONEYPOT_FIGURES, not_checked)
    return flags, notes, metrics


def _contract(
    hp: dict[str, Any], flags: list[str], notes: list[str],
    metrics: dict[str, Any], not_checked: list[str],
) -> None:
    # The verdict comes first, so that nothing after it can cost it.
    #   * Anything but a plain no (false, null, 0, empty) is a honeypot. That is
    #     how 0.7.2 read it, and it includes true, 1, "true" and also the text
    #     "false": an answer that is not a plain no is not taken for a no.
    #   * "Can sell" is said only on an explicit `false` from a simulation that
    #     explicitly succeeded.
    #   * Anything else (null, a missing field, a failed simulation) has
    #     established nothing.
    hr = obj(hp.get("honeypotResult"))
    is_honeypot = hr.get("isHoneypot")
    trapped = bool(is_honeypot)
    simulated = hp.get("simulationSuccess") is True
    if trapped:
        metrics["is_honeypot"] = True
        flags.append(
            f"HONEYPOT: you can buy but not sell — {hr.get('honeypotReason','no reason given')}."
        )
    elif is_honeypot is False and simulated:
        metrics["is_honeypot"] = False
        notes.append("Honeypot check: can sell")
    else:
        notes.append("Honeypot check: no result (the sell simulation did not run).")
        not_checked.append("honeypot (honeypot.is could not simulate a sell)")

    sim = obj(hp.get("simulationResult"))
    buy_tax = measure(sim.get("buyTax"))
    sell_tax = measure(sim.get("sellTax"))
    metrics["buy_tax_pct"] = buy_tax
    metrics["sell_tax_pct"] = sell_tax
    if buy_tax is not None or sell_tax is not None:
        notes.append(f"Buy tax: {pct(buy_tax)}   Sell tax: {pct(sell_tax)}")
        if sell_tax is not None and sell_tax > SELL_TAX_CEILING_PCT:
            flags.append(f"Sell tax {pct(sell_tax)} — the contract skims you on exit.")
    if sell_tax is None and not trapped:
        not_checked.append("sell tax (not in honeypot.is's answer)")
    elif sell_tax is not None and sell_tax < 0 and not trapped:
        not_checked.append("sell tax (a negative figure in honeypot.is's answer)")

    open_source = obj(hp.get("contractCode")).get("openSource")
    metrics["open_source"] = open_source if isinstance(open_source, bool) else None
    if open_source is False:
        flags.append("Contract not fully open source — unverifiable behaviour.")
    elif open_source is not True and not trapped:
        not_checked.append("whether the contract source is published (not in honeypot.is's answer)")

    listed = hp.get("flags")
    for f in listed if isinstance(listed, list) else []:
        notes.append(f"flag: {f}")
