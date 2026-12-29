"""Analyzer tests for DexScreener data — fully mocked."""

from __future__ import annotations

import pytest

import memecheck


def test_clean_token_raises_no_flags(clean_dex_pairs) -> None:
    primary = clean_dex_pairs[0]
    flags, _notes, metrics = memecheck.analyze_dexscreener(primary, clean_dex_pairs)
    assert flags == []
    # Aggregation across the two pools
    assert metrics["liquidity_usd"] == 10_000_000
    assert metrics["volume_24h_usd"] == 4_800_000
    assert metrics["pool_count"] == 2
    assert metrics["chain"] == "solana"


def test_thin_pool_flags_liquidity_and_ratio_and_sells(thin_dex_pairs) -> None:
    primary = thin_dex_pairs[0]
    flags, _notes, metrics = memecheck.analyze_dexscreener(primary, thin_dex_pairs)
    assert metrics["liquidity_usd"] == 8_000
    # Multiple flags expected: thin liq + low liq/mc + sells > buys * 1.5
    joined = " ".join(flags).lower()
    assert "thin liquidity" in joined
    assert "liq/mc" in joined
    assert "sells heavily outpacing buys" in joined


def test_wash_trading_flagged(wash_dex_pairs) -> None:
    primary = wash_dex_pairs[0]
    flags, _notes, metrics = memecheck.analyze_dexscreener(primary, wash_dex_pairs)
    assert metrics["vol_liq_ratio"] == 100.0
    assert any("wash trading" in f.lower() for f in flags)


def test_metrics_shape_is_stable(clean_dex_pairs) -> None:
    primary = clean_dex_pairs[0]
    _flags, _notes, metrics = memecheck.analyze_dexscreener(primary, clean_dex_pairs)
    # JSON consumers depend on these keys existing.
    for k in (
        "chain", "dex", "base_symbol", "quote_symbol", "pool_count",
        "liquidity_usd", "market_cap_usd", "volume_24h_usd",
        "buys_24h", "sells_24h", "age_hours", "liq_mc_ratio", "vol_liq_ratio",
    ):
        assert k in metrics


def test_extreme_ratios_are_computed_before_limiting_the_reported_values(clean_dex_pairs) -> None:
    import json

    for cap in (float("inf"), "1e999", 10**400, 1e308):
        pool = dict(clean_dex_pairs[0], liquidity={"usd": 1e305}, marketCap=cap)
        flags, _, metrics = memecheck.analyze_dexscreener(pool, [pool])
        assert any("Liq/MC" in f for f in flags)
        assert 0 <= metrics["liq_mc_ratio"] <= 0.001
        json.dumps(metrics, allow_nan=False)

    pool = dict(clean_dex_pairs[0], liquidity={"usd": 1e301}, volume={"h24": 1e305})
    flags, _, metrics = memecheck.analyze_dexscreener(pool, [pool])
    assert metrics["vol_liq_ratio"] == pytest.approx(10000) and any("wash trading" in f for f in flags)


def test_an_indeterminate_ratio_is_never_a_clean_check(clean_dex_pairs) -> None:
    pool = dict(clean_dex_pairs[0], liquidity={"usd": "1e999"}, marketCap="1e999")
    _, _, metrics = memecheck.analyze_dexscreener(pool, [pool])
    assert metrics["liq_mc_ratio"] is None
    assert any("market cap" in entry for entry in metrics["not_checked"])


def test_pool_order_preserves_extreme_liquidity_differences() -> None:
    from memecheck.common.sources import _liq_of

    assert _liq_of({"liquidity": {"usd": "1e999"}}) > _liq_of({"liquidity": {"usd": 1e305}})
