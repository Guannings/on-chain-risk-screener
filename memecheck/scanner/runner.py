"""Pre-trade scanner runner.

Synchronous one-shot scan that pulls DexScreener / RugCheck / honeypot.is,
runs the analyzers, and optionally simulates exit-liquidity for a specified
buy size. Same behavior as the legacy memecheck.py — module split only.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Optional

from memecheck.common.analyzers import (
    analyze_dexscreener,
    analyze_honeypot,
    analyze_rugcheck,
    dexscreener_not_run,
    honeypot_not_run,
    unreadable,
)
from memecheck.common.format import fmt_usd, is_solana_address, json_safe, number, obj, pct
from memecheck.common.liquidity_math import (
    derive_reserves,
    fee_bps_for_dex,
    max_safe_buy_usd,
    round_trip_slippage,
)
from memecheck.common.sources import (
    EVM_CHAIN_IDS,
    fetch_dex_pairs,
    fetch_honeypot,
    fetch_rugcheck,
    normalise_chain,
)
from memecheck.common.verdict import (
    EXIT_SLIPPAGE_FLAG_PCT,
    EXIT_SLIPPAGE_SEVERE_PCT,
    THIN_LIQ_USD,
    exit_code_for,
    make_verdict,
)


def _analyze_exit_liquidity(
    primary: dict[str, Any],
    buy_size_usd: float,
    max_slippage_pct: float,
    fee_bps_override: Optional[int],
) -> tuple[list[str], list[str], dict[str, Any]]:
    """Simulate a buy_size_usd buy on the primary pool and report slippage.

    Whatever was established before something could not be read is kept: a price
    impact already flagged is not lost to a quote that came back in an odd shape.
    """
    flags: list[str] = []
    notes: list[str] = []
    metrics: dict[str, Any] = {
        "buy_size_usd": buy_size_usd,
        "max_slippage_pct": max_slippage_pct,
        "supported": False,
    }
    try:
        _exit_liquidity(primary, buy_size_usd, max_slippage_pct, fee_bps_override, flags, notes, metrics)
    except Exception as e:  # noqa: BLE001
        metrics["not_checked"] = [unreadable("the exit-liquidity simulation", e)]
    return flags, notes, metrics


def _exit_liquidity(
    primary: dict[str, Any],
    buy_size_usd: float,
    max_slippage_pct: float,
    fee_bps_override: Optional[int],
    flags: list[str],
    notes: list[str],
    metrics: dict[str, Any],
) -> None:
    derived = derive_reserves(primary)
    if derived is None:
        notes.append(
            "Exit simulator: pool reserves not available from DexScreener — skipping."
        )
        return

    base_r, quote_r, qp_usd = derived
    fee_bps = fee_bps_override if fee_bps_override is not None else fee_bps_for_dex(
        primary.get("dexId")
    )

    sim = round_trip_slippage(buy_size_usd, base_r, quote_r, qp_usd, fee_bps)
    if sim.get("price_impact_pct") == math.inf:
        # A pool that reports next to nothing (a liquidity of 1e-310): the purchase
        # is larger than the pool by more than a float can say. That is over every
        # threshold, and 0.7.2 flagged it ("moves the price inf% above displayed").
        metrics["supported"] = True
        metrics["fee_bps"] = fee_bps
        metrics["pool_quote_depth_usd"] = sim["pool_quote_depth_usd"]
        notes.append(
            f"Exit-liquidity simulator (buy size: {fmt_usd(buy_size_usd)}, fee {fee_bps} bps)"
        )
        notes.append("  The pool reports too little to buy from: the price impact has no upper limit.")
        flags.append(
            f"Buying {fmt_usd(buy_size_usd)} here moves the price beyond any figure above "
            f"displayed — this pool is too thin for your intended size."
        )
        return
    if sim.get("price_impact_pct") is None or not math.isfinite(sim["price_impact_pct"]):
        # Reserves, price or fee that give no figure (a negative reserve, a fee of
        # 100% or more): the simulation did not run, and saying nothing would read
        # as "no impact".
        notes.append(
            "Exit simulator: the pool's figures gave no price impact (reserves, price or "
            "fee out of range) — skipping."
        )
        return
    safe = max_safe_buy_usd(max_slippage_pct, base_r, quote_r, qp_usd, fee_bps)

    metrics["supported"] = True
    metrics["fee_bps"] = fee_bps
    metrics["pool_quote_depth_usd"] = sim["pool_quote_depth_usd"]
    metrics["displayed_price_usd"] = sim["displayed_price_usd"]
    metrics["effective_buy_price_usd"] = sim["effective_buy_price_usd"]
    metrics["round_trip_pct"] = sim["round_trip_pct"]
    metrics["realised_usd"] = sim["realised_usd"]
    metrics["price_impact_pct"] = sim["price_impact_pct"]
    metrics["max_safe_buy_usd"] = safe

    notes.append(
        f"Exit-liquidity simulator (buy size: {fmt_usd(buy_size_usd)}, fee {fee_bps} bps)"
    )
    notes.append(f"  Pool quote-side depth: {fmt_usd(sim['pool_quote_depth_usd'])}")
    if sim["displayed_price_usd"] is not None:
        notes.append(
            f"  Displayed price:     ${sim['displayed_price_usd']:.10g}"
        )
    if sim["effective_buy_price_usd"] is not None and sim["price_impact_pct"] is not None:
        notes.append(
            f"  Effective buy price: ${sim['effective_buy_price_usd']:.10g}  "
            f"(price impact {sim['price_impact_pct']:+.1f}%)"
        )
    if sim["round_trip_pct"] is not None and sim["realised_usd"] is not None:
        notes.append(
            f"  Immediate round-trip: {sim['round_trip_pct']:.2f}% loss  "
            f"(would get back {fmt_usd(sim['realised_usd'])})"
        )
        notes.append(
            "    — note: round-trip is bounded by ~2*fee on V2-style AMMs and "
            "is NOT a measure of 'stuck bag' risk."
        )
    notes.append(
        f"  To stay under {max_slippage_pct:.1f}% PRICE IMPACT, buy ≤ {fmt_usd(safe)}."
    )

    impact = sim["price_impact_pct"]
    if impact >= EXIT_SLIPPAGE_SEVERE_PCT:
        flags.append(
            f"Buying {fmt_usd(buy_size_usd)} here moves the price {impact:.0f}% above "
            f"displayed — this pool is too thin for your intended size."
        )
    elif impact >= EXIT_SLIPPAGE_FLAG_PCT:
        flags.append(
            f"Buying {fmt_usd(buy_size_usd)} here moves the price {impact:.1f}% above "
            f"displayed (above {EXIT_SLIPPAGE_FLAG_PCT:.0f}% threshold)."
        )

    # Realistic multi-pool estimate via Jupiter for Solana tokens.
    if str(primary.get("chainId") or "").lower() == "solana":
        from memecheck.common.jupiter import estimate_realistic_buy_for_solana
        base_mint = obj(primary.get("baseToken")).get("address")
        quote_mint = obj(primary.get("quoteToken")).get("address")
        if base_mint and quote_mint:
            # Jupiter's quote is a second opinion. If its answer cannot be read, the
            # single-pool result above stands as it is.
            try:
                jq = estimate_realistic_buy_for_solana(
                    base_mint=str(base_mint),
                    quote_mint=str(quote_mint),
                    buy_size_usd=buy_size_usd,
                    quote_price_usd=qp_usd,
                )
            except Exception:  # noqa: BLE001
                jq = None
            if jq is not None:
                metrics["jupiter_price_impact_pct"] = jq.price_impact_pct
                metrics["jupiter_route_hops"] = jq.route_hops
                metrics["jupiter_out_amount_atomic"] = jq.out_amount
                notes.append(
                    f"  Realistic (Jupiter, {jq.route_hops}-hop route): "
                    f"price impact {jq.price_impact_pct:+.2f}%  "
                    f"(vs {impact:+.2f}% V2 single-pool estimate)"
                )
                # If the V2 estimate fired a flag but Jupiter says impact
                # is actually small, soften with a note.
                if impact >= EXIT_SLIPPAGE_FLAG_PCT and jq.price_impact_pct < EXIT_SLIPPAGE_FLAG_PCT:
                    notes.append(
                        "  → Single-pool flag may be conservative; Jupiter "
                        "would route around the thin pool."
                    )
            else:
                notes.append(
                    "  Realistic (Jupiter): quote unavailable; V2 estimate only."
                )


def _read(
    what: str,
    analyze: Callable[..., tuple[list[str], list[str], dict[str, Any]]],
    *args: Any,
) -> tuple[list[str], list[str], dict[str, Any]]:
    """Run one analyzer; an answer it cannot read becomes a check that did not run.

    The analyzers read every field defensively and keep what they found when a part
    of an answer defeats them, so this is the last line and should never be
    reached: whatever shape an answer takes, the scan ends with a verdict and its
    documented exit code, never with a traceback (whose exit code, 1, means "red
    flags"). What it cannot do is keep flags the analyzer had found; that is why
    the analyzers do that themselves.
    """
    try:
        return analyze(*args)
    except Exception as e:  # noqa: BLE001
        reason = f"{what} — its answer could not be read ({type(e).__name__})"
        return [], [f"{what}: the answer could not be read ({type(e).__name__})."], {
            "available": False,
            "error_reason": reason,
            "not_checked": [reason],
        }


def run_token(
    addr: str,
    forced_chain: Optional[str] = None,
    as_json: bool = False,
    buy_size_usd: Optional[float] = None,
    max_slippage_pct: float = 5.0,
    fee_bps_override: Optional[int] = None,
) -> tuple[dict[str, Any], int]:
    """Run the full check. Returns (result_dict, exit_code).
       Prints human-readable output unless as_json=True.

    Exit codes: 0 every check ran and none raised a flag; 1 red flags (RISKY or
    HARD PASS); 2 honeypot; 3 no flags but one or more checks did not run, or no
    pool was found for the address at all. `result["not_checked"]` lists what did
    not run, `result["complete"]` is False whenever that list is not empty, and
    `result["market_data"]` is False when no pool was found (whatever the verdict).
    """
    result: dict[str, Any] = {
        "address": addr,
        "forced_chain": forced_chain,
        "chain_type": "solana" if is_solana_address(addr) else "evm",
        "chain": None,
        "market_data": False,
        "sources": {},
        "flags": [],
        "not_checked": [],
        "complete": False,
        "verdict": None,
    }
    if not as_json:
        print(f"\n########## memecheck: {addr} ##########")

    p, pairs, err = fetch_dex_pairs(addr, forced_chain)
    # The chain the token is on: the one asked for, else the one its pools are on.
    chain_name: Optional[str] = normalise_chain(forced_chain) or (
        (str(p.get("chainId") or "").lower() or None) if p else None
    )
    if chain_name is None and is_solana_address(addr):
        chain_name = "solana"
    result["chain"] = chain_name
    result["market_data"] = bool(p)

    all_flags: list[str] = []
    not_checked: list[str] = []
    dex_metrics: Optional[dict[str, Any]] = None
    honeypot_metrics: Optional[dict[str, Any]] = None

    if p:
        f, notes, dex_metrics = _read("market data", analyze_dexscreener, p, pairs)
        result["sources"]["dexscreener"] = {
            "flags": f, "notes": notes, "metrics": dex_metrics
        }
        if not as_json:
            print("\n--- Market (DexScreener) ---")
            for n in notes:
                print(f"  {n}")
        all_flags += f
        not_checked += dex_metrics["not_checked"]
    else:
        block = dexscreener_not_run(err)
        result["sources"]["dexscreener"] = block
        if not as_json:
            print(f"[DexScreener] {block['error']}")
        not_checked += block["not_checked"]

    # Exit-liquidity simulator runs only when the user specifies --buy-size,
    # because it's a per-user question (how much do you intend to put in?).
    # A size that is not a positive number was asked for and cannot be simulated:
    # that is a check that did not run, not a check that was not wanted.
    if buy_size_usd is not None and not (math.isfinite(buy_size_usd) and buy_size_usd > 0):
        not_checked.append(f"price impact (a buy size of {buy_size_usd!r} is not a positive number)")
    elif p and buy_size_usd is not None:
        f, notes, exit_metrics = _read(
            "exit-liquidity simulator", _analyze_exit_liquidity,
            p, buy_size_usd, max_slippage_pct, fee_bps_override,
        )
        result["sources"]["exit_simulator"] = {
            "flags": f, "notes": notes, "metrics": exit_metrics
        }
        if not as_json:
            print("\n--- Exit-liquidity simulator ---")
            for n in notes:
                print(f"  {n}")
        all_flags += f
        if exit_metrics.get("not_checked"):
            not_checked += exit_metrics["not_checked"]
        elif not exit_metrics.get("supported"):
            not_checked.append(
                f"price impact of a {fmt_usd(buy_size_usd)} buy (the pool's reserves gave no figure)"
            )

    if is_solana_address(addr):
        rep = fetch_rugcheck(addr)
        f, notes, rc_metrics = _read("contract and holders (RugCheck)", analyze_rugcheck, rep)
        # DexScreener gives no liquidity figure for bonding-curve pools, and none at
        # all for a token it does not list. RugCheck's report carries one (the dollars
        # in all the pools it knows), so the thin-liquidity check runs on that.
        dex_liquidity = dex_metrics.get("liquidity_usd") if dex_metrics else None
        rugcheck_liquidity = number(rc_metrics.get("total_market_liquidity_usd"))
        if dex_liquidity is None and rugcheck_liquidity is not None:
            notes.append(f"Liquidity in the pools RugCheck lists: {fmt_usd(rugcheck_liquidity)}")
            if rugcheck_liquidity < THIN_LIQ_USD:
                f.append(
                    f"Thin liquidity ({fmt_usd(rugcheck_liquidity)}, RugCheck's figure) — "
                    "you ARE the slippage on the way out."
                )
            not_checked[:] = [item for item in not_checked
                              if item != "liquidity size (no pool reports a figure)"]
        result["sources"]["rugcheck"] = {
            "flags": f, "notes": notes, "metrics": rc_metrics
        }
        if not as_json:
            print("\n--- Contract & holders (RugCheck / Solana) ---")
            for n in notes:
                print(f"  {n}")
        all_flags += f
        not_checked += rc_metrics["not_checked"]
    else:
        # honeypot.is is asked about one chain.
        cid = EVM_CHAIN_IDS.get(chain_name) if chain_name else None
        assumed_ethereum = cid is None
        if cid is None:
            # The chain is unknown, or it is one this tool has no chain id for. Up to
            # 0.7.2 the question then went to Ethereum without a word. It still goes
            # there, because a trap found at this address on Ethereum is worth knowing
            # (a fork such as PulseChain carries the same contracts at the same
            # addresses). What it cannot do is clear the token: a pass on Ethereum
            # says nothing about another chain, so the check is listed as not run.
            why = (
                "the chain is unknown: no pool with a readable chain was found and no --chain was given"
                if chain_name is None else f"no contract check exists here for chain '{chain_name}'"
            )
            hp = fetch_honeypot(addr, 1)
            f, notes, honeypot_metrics = _read("contract (honeypot.is)", analyze_honeypot, hp)
            f = [f"{flag} [honeypot.is was asked about this address on Ethereum]" for flag in f]
            notes = [f"Asked about this address on Ethereum: {why}.",
                     "A flag here counts. A pass here does not clear the token on its own chain."] + notes
            honeypot_metrics["asked_about"] = "ethereum"
            if honeypot_metrics.get("is_honeypot") is not True:
                honeypot_metrics["is_honeypot"] = None      # "false" would read as a cleared token
            honeypot_metrics["not_checked"] = [
                f"contract (honeypot, sell tax, source) on the token's own chain — {why}"
            ]
        else:
            hp = fetch_honeypot(addr, cid)
            f, notes, honeypot_metrics = _read("contract (honeypot.is)", analyze_honeypot, hp)
        result["sources"]["honeypot"] = {
            "chain_id": 1 if assumed_ethereum else cid,
            "chain_assumed": assumed_ethereum,
            "flags": f, "notes": notes, "metrics": honeypot_metrics,
        }
        if not as_json:
            label = (
                f"Ethereum, asked in place of {chain_name or 'an unknown chain'}"
                if assumed_ethereum else f"EVM chainID {cid}"
            )
            print(f"\n--- Contract (honeypot.is / {label}) ---")
            for n in notes:
                print(f"  {n}")
        all_flags += f
        not_checked += honeypot_metrics["not_checked"]

    verdict = make_verdict(all_flags, honeypot_metrics, not_checked, market_data=bool(p))
    result["flags"] = all_flags
    result["not_checked"] = not_checked
    result["complete"] = not not_checked
    result["verdict"] = verdict

    if not as_json:
        print("\n================ RED FLAGS ================")
        if all_flags:
            for fl in all_flags:
                print(f"  [!] {fl}")
        if not_checked:
            print("\n================ NOT CHECKED ================")
            for item in not_checked:
                print(f"  [?] {item}")
        print(f"\nVerdict: {verdict}")
        if not_checked and all_flags:
            open_checks = len(not_checked)
            print(
                f"         ({open_checks} check{'s' if open_checks != 1 else ''} did not run; "
                "the flags above are a minimum.)"
            )
        print("Not financial advice. The checks catch rugs, not bad bets.")

    # A label copied from a source as it came can be a number that is not one
    # (a token symbol of Infinity). The result is what `--json` prints and what a
    # caller of this function reads, so it holds nothing JSON cannot.
    return json_safe(result), exit_code_for(verdict, all_flags)
