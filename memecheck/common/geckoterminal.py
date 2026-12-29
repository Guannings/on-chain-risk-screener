"""GeckoTerminal fallback DEX data source.

When DexScreener returns an error or empty payload, we fall back to
GeckoTerminal (CoinGecko's on-chain analytics arm — US/UK based, free
public API, no auth). The endpoint we use:

    GET /api/v2/networks/{network}/tokens/{address}/pools

returns up to 20 pools for the token, sorted by depth. We pick the
deepest, then normalise its attributes into the same DexScreener pair
dict shape the rest of the codebase already consumes.

The trick: `derive_reserves` in `liquidity_math.py` only needs
`priceUsd`, `priceNative`, and `liquidity.usd` to compute V2-equivalent
reserves from GT's data. Everything downstream — flag rules, exit
sim — keeps working unchanged.

Caveats
-------
- GT's `volume_usd` keys differ from DexScreener's (`m5`, `h1`, `h24`
  vs `m5`, `h1`, `h6`, `h24`). We map the ones we need.
- GT doesn't publish per-side liquidity (base/quote token counts);
  we leave those keys absent so `derive_reserves` uses the fallback path.
- GT's chain slugs differ (`eth` vs `ethereum`). `CHAIN_DS_TO_GT`
  translates.
- GT publishes `transactions.h24.buys/sells` separately; we sum.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from memecheck.common.http import get_json


# DexScreener chain slugs → GeckoTerminal network slugs.
CHAIN_DS_TO_GT: dict[str, str] = {
    "ethereum": "eth",
    "bsc": "bsc",
    "base": "base",
    "arbitrum": "arbitrum",
    "polygon": "polygon_pos",
    "optimism": "optimism",
    "avalanche": "avax",
    "solana": "solana",
    "fantom": "ftm",
}


def _parse_iso_to_ms(s: Optional[str]) -> Optional[int]:
    if not s:
        return None
    try:
        # GT returns e.g. "2023-11-20T20:10:04Z"; Python <3.11 needs +00:00.
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, OSError):
        return None


def _split_token_id(tid: Optional[str]) -> Optional[str]:
    """GT token IDs look like 'solana_<MINT>' or 'eth_<ADDRESS>'. Returns just the address."""
    if not tid:
        return None
    _, _, rest = tid.partition("_")
    return rest or tid


def _split_name(name: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """'$WIF / SOL' → ('$WIF', 'SOL'). Falls back to (None, None) on weird input."""
    if not name or "/" not in name:
        return None, None
    base, _, quote = name.partition("/")
    return base.strip() or None, quote.strip() or None


def _to_float(x: Any) -> Optional[float]:
    try:
        return float(x)
    except (TypeError, ValueError, OverflowError):
        return None


def _gt_pool_to_ds_pair(pool: dict[str, Any], gt_chain_slug: str) -> Optional[dict[str, Any]]:
    """Convert one GT pool JSON to a DexScreener-shaped pair dict.

    Returns None if the pool is unusable (missing core price / depth), or if
    its JSON is not shaped as expected.
    """
    try:
        return _convert_gt_pool(pool, gt_chain_slug)
    except (AttributeError, TypeError, ValueError, KeyError, OverflowError):
        return None


def _convert_gt_pool(pool: dict[str, Any], gt_chain_slug: str) -> Optional[dict[str, Any]]:
    attrs = pool.get("attributes")
    rels = pool.get("relationships")
    if not isinstance(attrs, dict):
        return None
    if not isinstance(rels, dict):
        rels = {}

    price_usd = _to_float(attrs.get("base_token_price_usd"))
    price_native = _to_float(attrs.get("base_token_price_native_currency"))
    reserve_usd = _to_float(attrs.get("reserve_in_usd"))
    if not price_usd or not price_native or reserve_usd is None:
        return None

    base_addr = _split_token_id((rels.get("base_token") or {}).get("data", {}).get("id"))
    quote_addr = _split_token_id((rels.get("quote_token") or {}).get("data", {}).get("id"))
    base_sym, quote_sym = _split_name(attrs.get("name"))
    dex_id = (rels.get("dex") or {}).get("data", {}).get("id")
    pair_address = attrs.get("address")

    # Translate GT network slug back to DexScreener's convention.
    ds_chain = next(
        (k for k, v in CHAIN_DS_TO_GT.items() if v == gt_chain_slug),
        gt_chain_slug,
    )

    volume_block = attrs.get("volume_usd") or {}
    h24_vol = _to_float(volume_block.get("h24"))
    h1_vol = _to_float(volume_block.get("h1"))

    # Transaction counts only when GT states them: a count that is absent is
    # unknown, and writing a zero would read as "no trades". Each side by itself:
    # a pool that gives its sells and not its buys still adds to the sells (0.7.2
    # read the missing side as 0 and raised the sell-pressure flag on such a pool).
    txns_block = attrs.get("transactions") or {}
    h24_tx = txns_block.get("h24") if isinstance(txns_block, dict) else None
    txns: dict[str, Any] = {}
    if isinstance(h24_tx, dict):
        counts: dict[str, int] = {}
        for side in ("buys", "sells"):
            if h24_tx.get(side) is None:
                continue
            # Read as 0.7.2 read it: "" and [] are no trades. A value that is no
            # count at all leaves that side unknown; the pool is kept either way
            # (dropping it lost every flag the pool raised).
            try:
                counts[side] = int(h24_tx[side] or 0)
            except (TypeError, ValueError, OverflowError):
                continue
        if counts:
            txns = {"h24": counts}

    return {
        "_source": "geckoterminal",
        "chainId": ds_chain,
        "pairAddress": pair_address,
        "dexId": dex_id,
        "baseToken": {"address": base_addr, "symbol": base_sym, "name": base_sym},
        "quoteToken": {"address": quote_addr, "symbol": quote_sym, "name": quote_sym},
        "priceUsd": str(price_usd),
        "priceNative": str(price_native),
        "liquidity": {"usd": reserve_usd},
        "volume": {"h24": h24_vol, "h1": h1_vol},
        "txns": txns,
        "pairCreatedAt": _parse_iso_to_ms(attrs.get("pool_created_at")),
        "fdv": _to_float(attrs.get("fdv_usd")),
        "marketCap": _to_float(attrs.get("market_cap_usd")),
    }


def fetch_geckoterminal(
    addr: str,
    forced_chain: Optional[str] = None,
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]], Optional[str]]:
    """Try every plausible GT network slug for `addr`; return DS-shaped pairs.

    Returns (primary, all_pairs, error) — same shape as fetch_dexscreener.
    """
    # Determine which network slugs to try.
    if forced_chain:
        gt_slug = CHAIN_DS_TO_GT.get(forced_chain.lower(), forced_chain.lower())
        candidates = [gt_slug]
    else:
        # Try Solana first (memecoins live here), then EVMs by deployment volume.
        candidates = ["solana", "eth", "base", "bsc", "arbitrum"]

    last_err: Optional[str] = None
    for slug in candidates:
        url = f"https://api.geckoterminal.com/api/v2/networks/{slug}/tokens/{addr}/pools"
        data = get_json(url, timeout=15)
        if not isinstance(data, dict):
            last_err = "unexpected answer from GeckoTerminal (not a JSON object)"
            continue
        if "_error" in data:
            last_err = data["_error"]
            continue
        listed = data.get("data")
        pools = [pool for pool in listed if isinstance(pool, dict)] if isinstance(listed, list) else []
        if not pools:
            continue
        converted = [
            p for p in (_gt_pool_to_ds_pair(pool, slug) for pool in pools)
            if p is not None
        ]
        if not converted:
            continue
        # GT returns deepest-first already, but sort to be sure.
        converted.sort(
            key=lambda p: (p.get("liquidity") or {}).get("usd") or 0,
            reverse=True,
        )
        return converted[0], converted, None

    return None, [], last_err or "no pools on any GeckoTerminal network"


# ----------------------------- OHLCV (historical) -----------------------


def fetch_ohlcv(
    chain_ds: str,
    pool_address: str,
    *,
    timeframe: str = "hour",
    aggregate: int = 1,
    limit: int = 1000,
    before_timestamp: Optional[int] = None,
) -> Optional[list[list[float]]]:
    """Fetch OHLCV from GeckoTerminal. Returns a list of
    [unix_ts, open, high, low, close, volume] rows newest-first, or None.

    Free public endpoint, no auth. `timeframe` is one of {minute, hour, day};
    `aggregate` is the multiplier (e.g. timeframe=hour aggregate=4 → 4h candles).
    `limit` capped at 1000 by GT.
    """
    gt_slug = CHAIN_DS_TO_GT.get(chain_ds.lower(), chain_ds.lower())
    qs = f"aggregate={aggregate}&limit={limit}"
    if before_timestamp is not None:
        qs += f"&before_timestamp={before_timestamp}"
    url = (
        f"https://api.geckoterminal.com/api/v2/networks/{gt_slug}/pools/"
        f"{pool_address}/ohlcv/{timeframe}?{qs}"
    )
    data = get_json(url, timeout=15)
    if "_error" in data:
        return None
    rows = (data.get("data") or {}).get("attributes", {}).get("ohlcv_list")
    if not rows:
        return None
    return rows


def fetch_new_pools(chain_ds: str, page: int = 1) -> list[dict]:
    """Newly-created pools on a chain. Each scan gets ~20 candidates per page;
    GT serves up to page=10 (200 pools) before erroring."""
    gt_slug = CHAIN_DS_TO_GT.get(chain_ds.lower(), chain_ds.lower())
    url = f"https://api.geckoterminal.com/api/v2/networks/{gt_slug}/new_pools?page={page}"
    data = get_json(url, timeout=15)
    if "_error" in data:
        return []
    return data.get("data") or []


def fetch_top_pools(chain_ds: str, page: int = 1) -> list[dict]:
    """Top pools by 24h volume on a chain. Older pools with established
    history — the right candidate universe when looking for past rugs."""
    gt_slug = CHAIN_DS_TO_GT.get(chain_ds.lower(), chain_ds.lower())
    url = f"https://api.geckoterminal.com/api/v2/networks/{gt_slug}/pools?page={page}"
    data = get_json(url, timeout=15)
    if "_error" in data:
        return []
    return data.get("data") or []


def fetch_trending_pools(chain_ds: str, page: int = 1, duration: str = "24h") -> list[dict]:
    """Trending pools — captures pump-and-dump candidates."""
    gt_slug = CHAIN_DS_TO_GT.get(chain_ds.lower(), chain_ds.lower())
    url = (
        f"https://api.geckoterminal.com/api/v2/networks/{gt_slug}/"
        f"trending_pools?page={page}&duration={duration}"
    )
    data = get_json(url, timeout=15)
    if "_error" in data:
        return []
    return data.get("data") or []
