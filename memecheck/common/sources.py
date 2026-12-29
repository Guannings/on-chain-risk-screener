"""Data source clients: DexScreener, RugCheck, honeypot.is, GeckoTerminal.

Each function returns raw parsed JSON (or {'_error': ...}) so analyzers can
be tested independently of network behavior.

Multi-source DEX dispatch
-------------------------
`fetch_dex_pairs` is the unified entry point for the rest of the codebase.
It tries each source in `_DEX_SOURCE_NAMES` (by name, looked up dynamically
so tests can monkey-patch each individually) and returns the first
non-empty result. Currently DexScreener first, GeckoTerminal as fallback.
"""

from __future__ import annotations

import sys
from typing import Any, Optional

from memecheck.common.format import number, obj, raw_measure
from memecheck.common.http import as_object, get_json

# DexScreener chainId -> numeric EVM chain id (what honeypot.is is asked with).
# honeypot.is itself answers for Ethereum, BSC and Base only (checked 2026-12-28);
# for the others it replies "Invalid chain", which the scan reports as a check
# that could not be run.
EVM_CHAIN_IDS: dict[str, int] = {
    "ethereum": 1, "eth": 1,
    "bsc": 56, "binance": 56,
    "base": 8453,
    "arbitrum": 42161, "arb": 42161,
    "polygon": 137, "matic": 137,
    "optimism": 10, "op": 10,
    "avalanche": 43114, "avax": 43114,
}

# Names people type -> the name DexScreener uses for the chain.
CHAIN_ALIASES: dict[str, str] = {
    "eth": "ethereum", "mainnet": "ethereum",
    "binance": "bsc", "bnb": "bsc",
    "arb": "arbitrum",
    "matic": "polygon", "pol": "polygon",
    "op": "optimism",
    "avax": "avalanche",
    "sol": "solana",
}


def normalise_chain(name: Optional[str]) -> Optional[str]:
    """'ETH' -> 'ethereum', 'arb' -> 'arbitrum'; any other name is lower-cased and kept."""
    if not name or not name.strip():
        return None
    key = name.strip().lower()
    return CHAIN_ALIASES.get(key, key)


def _liq_of(p: dict[str, Any]) -> Any:
    """The pool's reported dollar liquidity as given, 0 when it reports none (or junk).

    The pools are put in order by this figure, and the order decides which chain a
    token is scanned on. So the figure is the one 0.7.2 sorted on, untouched when it
    is a number: a whole number stays whole (9007199254740993 is above
    9007199254740992.0, though as floats they tie), infinity stays above any whole
    number, `true` is 1, and not-a-number stays what it is, so that the sort does
    with it what it did in 0.7.2 (read as zero, that pool would go last). Text
    that holds a number is read; anything else is 0.
    """
    figure = obj(p.get("liquidity")).get("usd")
    if isinstance(figure, (int, float)):
        return figure or 0
    return raw_measure(figure) or 0.0


def _chain_of(p: dict[str, Any]) -> str:
    return str(p.get("chainId") or "").lower()


def fetch_dexscreener(
    addr: str, forced_chain: Optional[str] = None
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]], Optional[str]]:
    """Return (primary_pair, same_chain_pairs, error).

    primary = deepest pool (used for price/label); same_chain_pairs = every
    pool for this token on the primary's chain (used for aggregated
    liquidity/volume).
    """
    data = as_object(
        get_json(f"https://api.dexscreener.com/latest/dex/tokens/{addr}"), "DexScreener"
    )
    if "_error" in data:
        return None, [], data["_error"]
    listed_pairs = data.get("pairs")
    pairs = [p for p in listed_pairs if isinstance(p, dict)] if isinstance(listed_pairs, list) else []
    if not pairs:
        return None, [], "No DEX pairs found (unlisted, wrong address, or chain not indexed)."
    pairs.sort(key=_liq_of, reverse=True)
    # Lock to one chain so we never sum liquidity across different deployments.
    wanted = normalise_chain(forced_chain)
    chain = wanted if wanted else _chain_of(pairs[0])
    same_chain = [p for p in pairs if _chain_of(p) == chain]
    if not same_chain:
        # Only possible when a chain was asked for. Falling back to every pool would add
        # up liquidity from different deployments and call the sum this chain's.
        listed = sorted({_chain_of(p) or "?" for p in pairs})
        return None, [], (
            f"No pools for this token on chain '{forced_chain}'. "
            f"DexScreener lists it on: {', '.join(listed)}."
        )
    same_chain.sort(key=_liq_of, reverse=True)
    return same_chain[0], same_chain, None


def fetch_rugcheck(mint: str) -> dict[str, Any]:
    """Full report carries holders + authorities; summary is the fallback."""
    rep = as_object(get_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report"), "RugCheck")
    if "_error" in rep:
        # The summary carries the score, the risks and one LP-locked figure, and nothing
        # about authorities or holders. analyze_rugcheck reports those as not checked.
        rep = as_object(
            get_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary"), "RugCheck"
        )
    return rep


def fetch_honeypot(addr: str, chain_id: int) -> dict[str, Any]:
    return as_object(
        get_json(f"https://api.honeypot.is/v2/IsHoneypot?address={addr}&chainID={chain_id}"),
        "honeypot.is",
    )


# ----------------------------- multi-source DEX dispatch -----------------


def _try_dexscreener(
    addr: str, forced_chain: Optional[str]
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]], Optional[str]]:
    return fetch_dexscreener(addr, forced_chain)


def _try_geckoterminal(
    addr: str, forced_chain: Optional[str]
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]], Optional[str]]:
    # Import lazily so a GT-module load error doesn't break sources.py at import time.
    from memecheck.common.geckoterminal import fetch_geckoterminal
    return fetch_geckoterminal(addr, forced_chain)


# Dynamic dispatch by name so individual sources are monkey-patchable in tests.
# Order: DexScreener first (richer per-side liquidity, faster), GT as fallback.
_DEX_SOURCE_NAMES: tuple[str, ...] = ("_try_dexscreener", "_try_geckoterminal")


def fetch_dex_pairs(
    addr: str, forced_chain: Optional[str] = None
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]], Optional[str]]:
    """Multi-source DEX pair lookup with automatic fallback.

    Returns the first source that yields a non-empty primary pair. Adds a
    `_source` key to the primary dict so callers know which feed it came
    from. Falls through every source on errors; when all fail, the error
    says what each one answered.

    A chain given by the caller is normalised first ('eth' -> 'ethereum'), so
    every source is asked about the same chain.
    """
    chain = normalise_chain(forced_chain)
    errors: list[str] = []
    module = sys.modules[__name__]
    for name in _DEX_SOURCE_NAMES:
        fn = getattr(module, name)
        primary, pairs, err = fn(addr, chain)
        if primary is not None:
            # Tag the source so downstream code can attribute / log.
            if "_source" not in primary:
                primary["_source"] = name.replace("_try_", "")
            return primary, pairs, err
        if err:
            errors.append(f"{name.replace('_try_', '')}: {err}")
    return None, [], " | ".join(errors) if errors else None
