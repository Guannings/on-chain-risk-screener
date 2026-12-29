#!/usr/bin/env python3
"""Run 0.7.2 and this version side by side and check that this one is never milder.

Version 0.8.0 changed how `scan` reads its sources and how `watch` measures a
fall. The rule it was held to: whatever 0.7.2 flagged, refused or alerted on is
still flagged, refused or alerted on, and no later, on any answer, however
malformed. This script checks that rule on the inputs it generates.

    git archive v0.7.2 memecheck | tar -x -C /tmp/v072      # the published code
    python scripts/compare_with_0_7_2.py --old /tmp/v072

It generates the same inputs for both versions from a seed, runs each version in
a process of its own, and compares:

  * scans: thousands of DexScreener, RugCheck and honeypot.is answers, most of
    them with one or more fields replaced by something that does not belong
    there (text for a number, true, NaN, 1e999, a list, nothing);
  * the pool a scan is made on: lists of pools on one to three chains with odd
    liquidity figures, through each version's own sorting and choice of chain;
  * `prep`: the same answers with a plan asked for next to them, the numbers of
    the plan sometimes ones no plan can be made of, in text and in JSON;
  * the command line end to end, with only the HTTP request replaced: figures
    at the edge of what a float holds, the GeckoTerminal fallback, pools on
    several chains, option values `scan` cannot use;
  * the monitor's rules: liquidity tapes at real poll timing (steps down,
    bleeds, bumps, gaps in the readings), tick by tick;
  * alert delivery: tapes with two channels that are each down for parts of the
    run, and whether every message 0.7.2 got through is through by then;
  * how `watch` reads a poll: sequences of pool answers with odd figures;
  * `cex-watch`: sequences of exchange tickers with odd figures, rule by rule;
  * `cex-prep`: tickers that raise any number of the screen's flags, with a plan
    asked for next to them.

It exits 1 if a scan that 0.7.2 called HONEYPOT, HARD PASS or RISKY comes out
lower now, or with fewer flags (in `scan`, in `prep` or in `cex-prep`), if
another pool is scanned, if a plan is printed where 0.7.2 refused one, if on any
tick or poll the rules say less than they did, or if a channel gets an alert
later than it did or not at all. Where 0.7.2 ended in a traceback there was no
result to compare with; those cases are counted and shown, not failed.

One difference is counted and not failed, because it is on purpose: 0.7.2 took
a pool liquidity of infinity for a reading, also for its baseline, after which
every later reading was "under the floor". Here such a poll is not a reading.

Nothing here touches the network: the sources are replaced and sockets refused.
The journal `prep` writes goes to a folder that is deleted afterwards.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import copy
import io
import json
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterator, Optional

SOL = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
EVM = "0x1111111111111111111111111111111111111111"
NAN, INF = float("nan"), float("inf")

# What a field can hold when it does not hold what it should.
JUNK: list[Any] = [
    None, True, False, 0, 1, -1, 5, "x", "12.5", "", [], {}, [1], [None], {"a": 1}, NAN, INF, -INF,
    1e30, -1e30, "1e999", "-1e999", 10 ** 400, -(10 ** 400), "true", "false", "yes", "nan", "0", 0.0, 99.9, 1e-9,
]


# ----------------------------- scan inputs -----------------------------------


def _dex_pair(rng: random.Random, chain: str) -> dict[str, Any]:
    liq = rng.choice([500.0, 5_000.0, 15_000.0, 25_000.0, 80_000.0, 2_000_000.0])
    mcap = liq * rng.choice([2, 10, 40, 200, 2000])
    vol = liq * rng.choice([0.001, 0.02, 0.5, 3, 60, 250])
    price = rng.choice([0.0001, 0.5, 3.0])
    native = price / 150.0
    quote_reserve = liq / 2 / 150.0
    pair: dict[str, Any] = {
        "chainId": chain, "dexId": rng.choice(["raydium", "uniswap", "pumpfun"]), "pairAddress": "PAIR1",
        "baseToken": {"symbol": "TOK", "address": "TokenMint"},
        "quoteToken": {"symbol": "SOL", "address": "So11111111111111111111111111111111111111112"},
        "priceUsd": str(price), "priceNative": str(native),
        "liquidity": {"usd": liq, "base": quote_reserve / native, "quote": quote_reserve},
        "volume": {"h24": vol},
        "txns": {"h24": {"buys": rng.choice([0, 3, 50, 400]), "sells": rng.choice([0, 3, 50, 400, 2000])}},
        "marketCap": mcap, "fdv": mcap * 1.1,
        "pairCreatedAt": NOW_MS - int(rng.choice([1, 10, 30, 400, 9000]) * 3_600_000),
    }
    if rng.random() < 0.1:
        del pair["liquidity"]
    return pair


def _rug_report(rng: random.Random) -> dict[str, Any]:
    markets: list[dict[str, Any]] = []
    for _ in range(rng.choice([0, 1, 1, 2, 4])):
        pooled = rng.choice([100.0, 5_000.0, 400_000.0])
        share = rng.choice([0.0, 0.1, 0.45, 0.5, 0.6, 1.0])
        lp: dict[str, Any] = {"lpLockedPct": round(share * 100, 2), "lpLockedUSD": pooled * share,
                              "baseUSD": pooled / 2, "quoteUSD": pooled / 2}
        if rng.random() < 0.2:
            for key in ("lpLockedUSD", "baseUSD", "quoteUSD"):
                del lp[key]
        if rng.random() < 0.15:
            lp["lpLockedPct"] = rng.choice([0.0, 10.0, 49.0, 51.0, 100.0])     # disagrees with the dollars
        markets.append({"marketType": "raydium", "lp": lp})
    holders = [{"pct": rng.choice([0.5, 2.0, 4.0, 9.0, 30.0]), "insider": rng.random() < 0.15, "owner": f"W{i}"}
               for i in range(rng.choice([0, 3, 10, 20]))]
    risks = [{"name": rng.choice(["Low Liquidity", "Mutable metadata", "Single holder ownership"]),
              "level": rng.choice(["danger", "warn", "info", "warning"]), "description": "d"}
             for _ in range(rng.choice([0, 0, 1, 2, 3]))]
    mint = rng.choice([None, None, "MintAuth"])
    freeze = rng.choice([None, None, None, "FreezeAuth"])
    report: dict[str, Any] = {
        "score": rng.choice([1, 500, 20000]), "score_normalised": rng.choice([1, 20, 60]),
        "rugged": rng.random() < 0.05,
        "token": {"mintAuthority": mint, "freezeAuthority": freeze, "supply": 10 ** 15},
        "mintAuthority": mint, "freezeAuthority": freeze, "markets": markets, "topHolders": holders, "risks": risks,
        "totalMarketLiquidity": sum(m["lp"].get("baseUSD", 0) + m["lp"].get("quoteUSD", 0) for m in markets),
    }
    if rng.random() < 0.08:        # the summary RugCheck sends when the full report fails
        report = {"tokenProgram": "Tokenkeg", "tokenType": "", "risks": risks, "score": report["score"],
                  "score_normalised": report["score_normalised"], "lpLockedPct": rng.choice([0.0, 30.79, 90.44])}
    if rng.random() < 0.05:
        report = {"_error": "HTTP 502 for https://api.rugcheck.xyz"}
    return report


def _honeypot(rng: random.Random) -> dict[str, Any]:
    answer: dict[str, Any] = {
        "honeypotResult": {"isHoneypot": rng.random() < 0.15, "honeypotReason": "cannot sell"},
        "simulationSuccess": rng.random() < 0.9,
        "simulationResult": {"buyTax": rng.choice([0, 1, 5, 12]), "sellTax": rng.choice([0, 1, 9.9, 10, 10.1, 60])},
        "contractCode": {"openSource": rng.random() < 0.8}, "flags": [], "chain": {"id": "1"},
    }
    if rng.random() < 0.06:
        answer = {"_error": rng.choice(["HTTP 400 for URL: Invalid chain", "HTTP 429", "timed out", "HTTP 404"])}
    elif rng.random() < 0.04:
        del answer["honeypotResult"]["isHoneypot"]
    return answer


def _paths(node: Any, path: tuple = ()) -> list[tuple]:
    """Every position in a nested answer, containers included."""
    out: list[tuple] = []
    if isinstance(node, dict):
        for key, value in node.items():
            out.append(path + (key,))
            out.extend(_paths(value, path + (key,)))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            out.append(path + (i,))
            out.extend(_paths(value, path + (i,)))
    return out


def _spoil(rng: random.Random, payload: Any, source: str, changed: list) -> Any:
    """A copy of the answer with one position replaced by something from JUNK."""
    if not isinstance(payload, (dict, list)):
        return payload
    payload = copy.deepcopy(payload)
    paths = _paths(payload)
    if not paths:
        return payload
    path = rng.choice(paths)
    junk = rng.choice(JUNK)
    node = payload
    try:
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = junk
    except (KeyError, IndexError, TypeError):
        return payload
    changed.append((source, ".".join(map(str, path)), repr(junk)[:24]))
    return payload


def scan_case(seed: str, i: int) -> dict[str, Any]:
    rng = random.Random(f"{seed}:scan:{i}")
    solana = rng.random() < 0.5
    addr = SOL if solana else EVM
    chain = "solana" if solana else rng.choice(["ethereum", "ethereum", "bsc", "base", "pulsechain", "arbitrum"])
    changed: list = []
    pairs: list[Any] = [_dex_pair(rng, chain) for _ in range(rng.choice([1, 1, 2, 5]))]
    rug = _rug_report(rng) if solana else None
    hp = None if solana else _honeypot(rng)
    mode = rng.random()
    spoiled = 0 if mode < 0.25 else (1 if mode < 0.7 else rng.choice([2, 3, 5]))
    for _ in range(spoiled):
        if rng.random() < 0.4:
            j = rng.randrange(len(pairs))
            pairs[j] = _spoil(rng, pairs[j], f"dex[{j}]", changed)
        elif solana:
            rug = _spoil(rng, rug, "rug", changed)
        else:
            hp = _spoil(rng, hp, "hp", changed)
    # The chain the pools are on stays readable: with another chain the two versions
    # ask different services, by design, and there is nothing to compare.
    for pair in pairs:
        if isinstance(pair, dict):
            pair["chainId"] = chain
    usable = [pair for pair in pairs if isinstance(pair, dict)]
    if rng.random() < 0.04 or not usable:
        dex: tuple = (None, [], "No DEX pairs found")
        changed.append(("dex", "*", "no pools"))
    else:
        dex = (usable[0], usable, None)
    jupiter = rng.choice([
        {"_error": "HTTP 503"}, [1, 2], "text", {"outAmount": "x"}, None,
        {"outAmount": 10 ** 400, "priceImpactPct": "1e999"},
        {"inputMint": "a", "outputMint": "b", "inAmount": "1000", "outAmount": "900",
         "priceImpactPct": rng.choice(["0.001", "0.2", "0.9"]), "routePlan": [1, 2]},
    ])
    return {"addr": addr, "dex": dex, "rug": rug, "hp": hp, "changed": changed,
            "buy": rng.choice([None, None, 50.0, 500.0, 20000.0]), "jupiter": jupiter}


# ----------------------------- pool lists ------------------------------------

# What the figure the pools are put in order by can hold and still be compared
# by 0.7.2 (text or a list there ended its sort in a traceback).
ORDER_JUNK: list[Any] = [
    NAN, INF, -INF, 10 ** 400, -(10 ** 400), True, False, 0, 0.0, None, -1, 5, 1e30, -1e30,
    2 ** 53, 2 ** 53 + 1, float(2 ** 53), 9007199254740993, 1e308, "x", [1],
]


def pools_case(seed: str, i: int) -> list[dict[str, Any]]:
    """Pools of one token on one to three chains, in the order a source might list them."""
    rng = random.Random(f"{seed}:pools:{i}")
    chains = rng.choice([["ethereum"], ["ethereum", "bsc"], ["ethereum", "bsc", "base"], ["solana"]])
    pairs = []
    for k in range(rng.choice([2, 3, 5])):
        pair = _dex_pair(rng, rng.choice(chains))
        pair["pairAddress"] = f"pool{k}"
        pairs.append(pair)
    for _ in range(rng.choice([0, 1, 1, 2, 3])):
        pair = rng.choice(pairs)
        if rng.random() < 0.9:
            pair["liquidity"] = {"usd": rng.choice(ORDER_JUNK)}
        else:
            pair["liquidity"] = rng.choice([None, {}, {"usd": None}])
    return pairs


# ----------------------------- prep inputs -----------------------------------


def prep_numbers(seed: str, i: int) -> dict[str, Any]:
    """The account, risk, entry, stop, leverage and funding typed next to the token.

    Most runs give no leverage and no funding, which is a plain `prep`: 0.7.2 then
    planned with whatever leverage fitted, this version plans a spot purchase and
    has no plan when the purchase would be larger than the account.
    """
    rng = random.Random(f"{seed}:prep:{i}")
    entry = rng.choice([1.0, 0.5, 2.0, 100.0])
    # how far under the entry the stop is, as a share of it (above it when negative)
    away = rng.choice([0.001, 0.001, 0.01, 0.05, 0.2, -0.05, -0.2])
    numbers: dict[str, Any] = {
        "account": rng.choice([1000.0, 50.0, 250_000.0]), "risk": rng.choice([1.0, 0.5, 5.0, 100.0]),
        "entry": entry, "stop": entry * (1 - away), "leverage": rng.choice([None, None, None, 3.0, 20.0]),
        "funding": rng.choice([None, None, None, 0.01]),
    }
    if rng.random() < 0.15:
        numbers[rng.choice(["account", "risk", "entry", "stop", "leverage"])] = rng.choice(
            [NAN, INF, -1.0, 0.0, 1e308, -3.0, 1e-320])
    return numbers


def run_style(seed: str, i: int) -> tuple[bool, bool]:
    """(as JSON, with --force) for a `prep` or `cex-prep` run: mostly text, as people run it."""
    rng = random.Random(f"{seed}:style:{i}")
    return rng.random() < 0.4, rng.random() < 0.1


# ----------------------------- the command line, end to end -------------------

TOKENS = "dexscreener.com/latest/dex/tokens"
# Sets of pool liquidities, in dollars and cents, that add up to $20,000.00, the
# thin-liquidity line: Python's own sum() puts them just under it.
TO_THE_CENT = [[16738.42, 1815.08, 1149.1, 297.4], [1163.35, 1054.31, 620.37, 600.05, 16561.92]]
UNUSABLE_OPTIONS = [
    ["--buy-size", "0"], ["--buy-size", "-5"], ["--buy-size", "nan"], ["--max-slippage", "0"],
    ["--buy-size", "100", "--max-slippage", "-1"], ["--buy-size", "100", "--fee-bps", "10000"],
    ["--fee-bps", "-1"], ["--liq", "1"], ["--lev", "5"], ["--liq", "1", "--lev", "0"],
    ["--liq", "-1", "--lev", "5"], ["--liq", "nan", "--lev", "5"],
]


def _gecko_pool(rng: random.Random, slug: str, k: int) -> dict[str, Any]:
    liq = rng.choice([500.0, 5_000.0, 15_000.0, 25_000.0, 80_000.0, 2_000_000.0])
    price = rng.choice([0.0001, 0.5, 3.0])
    hours = rng.choice([1, 10, 30, 400, 9000])
    # the moment NOW_MS, less so many hours, written as GeckoTerminal writes a time
    created = _iso(NOW_MS - hours * 3_600_000)
    return {
        "id": f"{slug}_pool{k}", "type": "pool",
        "attributes": {
            "base_token_price_usd": str(price), "base_token_price_native_currency": str(price / 150.0),
            "reserve_in_usd": str(liq), "name": "TOK / WETH", "address": f"0xpool{k}",
            "volume_usd": {"h24": str(liq * rng.choice([0.001, 0.02, 0.5, 3, 60, 250])), "h1": "10"},
            "transactions": {"h24": {"buys": rng.choice([0, 3, 50, 400]), "sells": rng.choice([0, 3, 50, 400, 2000])}},
            "pool_created_at": created, "fdv_usd": str(liq * rng.choice([2, 10, 40, 200, 2000])),
            "market_cap_usd": rng.choice([None, str(liq * 30)]),
        },
        "relationships": {"base_token": {"data": {"id": f"{slug}_0xTok"}}, "quote_token": {"data": {"id": f"{slug}_0xWeth"}},
                          "dex": {"data": {"id": rng.choice(["uniswap_v2", "pancakeswap", "raydium"])}}},
    }


def _iso(ms: int) -> str:
    import datetime as _dt

    return _dt.datetime.fromtimestamp(ms / 1000, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def e2e_case(seed: str, i: int) -> dict[str, Any]:
    """One run of the command line, and what each address it asks answers.

    Everything above replaces a function inside the scanner. Here only the HTTP
    request is replaced, so each version's own reading of the answers runs.
    """
    rng = random.Random(f"{seed}:e2e:{i}")
    kind = rng.choice(["figures", "figures", "gecko", "options", "chains"])
    addr, extra = EVM, []
    table: list[list[Any]] = []
    if kind == "gecko":                         # DexScreener lists nothing; GeckoTerminal is asked, network by network
        solana = rng.random() < 0.3
        addr = SOL if solana else EVM
        slug = "solana" if solana else rng.choice(["eth", "eth", "base", "bsc", "arbitrum"])
        pools = [_gecko_pool(rng, slug, k) for k in range(rng.choice([1, 1, 2, 4]))]
        for _ in range(rng.choice([0, 1, 1, 2])):
            counts = rng.choice(pools)["attributes"]["transactions"]["h24"]
            counts[rng.choice(["buys", "sells"])] = rng.choice(["", [], {}, "x", None, 12.7, "12", True, 0])
        table.append([TOKENS, rng.choice([{"pairs": []}, {"pairs": None}, 500])])
        table.append([f"networks/{slug}/tokens", {"data": pools}])
        table.append(["rugcheck.xyz", _rug_report(rng)] if solana else ["honeypot.is", _honeypot(rng)])
    elif kind == "chains":                      # the choice of pool decides which chain's contract is asked about
        pairs = pools_case(seed, i)
        if pairs[0]["chainId"] == "solana":
            addr = SOL
            table.append(["rugcheck.xyz", _rug_report(rng)])
        table.append([TOKENS, {"pairs": pairs}])
        for chain_id in ("1", "56", "8453"):
            table.append([f"chainID={chain_id}", _honeypot(rng)])
        table.append(["honeypot.is", _honeypot(rng)])
    else:
        pairs = [_dex_pair(rng, "ethereum") for _ in range(rng.choice([1, 2, 3]))]
        if kind == "options":
            extra = list(rng.choice(UNUSABLE_OPTIONS))
        else:                                   # figures at the edge of what a float holds
            edge = rng.choice(["tiny", "counts", "ratio", "to the cent"])
            if edge == "tiny":
                pairs[0]["liquidity"] = rng.choice([{"usd": 1e-310}, {"usd": 5e-324},
                                                    {"usd": 80_000.0, "base": 1e6, "quote": 1e-310}])
                extra = ["--buy-size", rng.choice(["100", "5000"])]
            elif edge == "counts":
                pairs[0]["txns"] = {"h24": {"buys": 2 ** 53, "sells": 3 * 2 ** 52 + rng.choice([0, 1, 2])}}
                if len(pairs) > 1:
                    pairs[1]["txns"] = {"h24": {"buys": rng.choice([0, 0.0]), "sells": rng.choice([0, 0.0, False])}}
                    del pairs[2:]
            elif edge == "ratio":
                del pairs[1:]
                pairs[0]["liquidity"] = {"usd": rng.choice([34587645138205406, 34587645138205407, 9007199254740995])}
                pairs[0]["marketCap"] = rng.choice([1152921504606846977, 1152921504606846976])
                pairs[0]["volume"] = {"h24": rng.choice([450359962737049790, 450359962737049750, 1])}
            else:
                pairs = []
                for cents in rng.choice(TO_THE_CENT):
                    pair = _dex_pair(rng, "ethereum")
                    pair["liquidity"] = {"usd": cents}
                    pairs.append(pair)
        table.append([TOKENS, {"pairs": pairs}])
        table.append(["honeypot.is", _honeypot(rng)])
    if kind != "options" and rng.random() < 0.3:
        argv = ["prep", addr, "--account", "1000", "--entry", "1", "--stop", rng.choice(["0.9", "0.999", "0.5"])]
    else:
        argv = ["scan", addr] + extra
    return {"kind": kind, "argv": argv, "table": table}


# ----------------------------- pool polls --------------------------------------

POLL_JUNK: list[Any] = [
    None, True, False, 0, 1, -1, 5, "x", "12.5", "", [], {}, [1], {"a": 1}, NAN, INF, -INF, 1e30, -1e30,
    "1e999", "-1e999", "true", "nan", "0", 0.0, 99.9, 1e-9, -0.5, "-0.5", 1e308,
]
POLL_FIELDS = [("priceUsd",), ("priceNative",), ("liquidity",), ("liquidity", "usd"), ("liquidity", "base"),
               ("liquidity", "quote")]


def polls_case(seed: str, i: int) -> list[dict[str, Any]]:
    """Fourteen polls of one pool, 5.3 s apart; one to three figures among them are not figures."""
    rng = random.Random(f"{seed}:polls:{i}")
    n = 14
    shape = rng.choice(["flat", "flat", "drop", "bleed", "dollars only"])
    levels = [1.0] * n
    if shape == "drop":
        at, depth = rng.randrange(3, n), rng.choice([0.85, 0.7, 0.45, 0.2])
        levels = [1.0 if k < at else depth for k in range(n)]
    elif shape == "bleed":
        levels = [1.0 - 0.02 * k for k in range(n)]
    polls: list[dict[str, Any]] = [
        {"chainId": "ethereum", "dexId": "uniswap", "pairAddress": "0xpool", "priceUsd": "0.5",
         "priceNative": "0.0033",
         "liquidity": {"usd": 100_000.0 * level, "base": 100_000.0 * level, "quote": 330.0 * level}}
        for level in levels]
    if shape == "dollars only":
        for poll in polls:
            del poll["liquidity"]["base"], poll["liquidity"]["quote"]
    for _ in range(rng.choice([1, 1, 1, 2, 3])):
        k = rng.choice([0, 0, 1, 2, rng.randrange(n), rng.randrange(n), n - 1])
        path = rng.choice(POLL_FIELDS)
        node: Any = polls[k]
        try:
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = copy.deepcopy(rng.choice(POLL_JUNK))
        except (KeyError, TypeError):
            pass
    return polls


# ----------------------------- exchange tickers -------------------------------

TICKER = {"symbol": "PF_XRPUSD", "markPrice": 2.0, "indexPrice": 2.0, "fundingRate": 0.0, "fundingRatePrediction": 0.0,
          "openInterest": 1_000_000.0, "vol24h": 1_000_000.0, "bid": 1.999, "ask": 2.001, "change24h": 1.0}
TICKER_JUNK: list[Any] = [
    None, True, False, 0, 1, -1, 5, "x", "12.5", "", [], {}, [1], NAN, INF, -INF, 1e30, -1e30, "1e999", "-1e999",
    "true", "nan", "0", 0.0, 99.9, 1e-9, 1e308, 1e-320,
]


def ticker_case(seed: str, i: int) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Three polls of one contract, and the side the watch was told (`--side`), if any.

    In one or two of the polls a field holds what it should not; in some there is a
    real move as well, so that more than one rule has something to say.
    """
    rng = random.Random(f"{seed}:ticker:{i}")
    polls = [dict(TICKER) for _ in range(3)]
    if rng.random() < 0.5:
        polls[2]["openInterest"] = rng.choice([700_000.0, 850_000.0])
        polls[rng.randrange(3)]["fundingRate"] = rng.choice([0.0002, -0.0004, 0.00005, 0.00006, -0.00006])
    fields = [key for key in TICKER if key != "symbol"]
    for _ in range(rng.choice([1, 1, 2, 3])):
        polls[rng.randrange(3)][rng.choice(fields)] = rng.choice(TICKER_JUNK)
    return polls, rng.choice([None, None, "long", "short"])


def cex_prep_ticker(seed: str, i: int) -> dict[str, Any]:
    """A ticker for `cex-prep`: any of the screen's figures at a level that raises its flag."""
    rng = random.Random(f"{seed}:cexprep:{i}")
    ticker = dict(TICKER)
    for field, flagged in (("fundingRate", 0.002), ("indexPrice", 1.9), ("vol24h", 100.0), ("ask", 2.05),
                           ("change24h", 25.0)):
        if rng.random() < 0.5:
            ticker[field] = flagged
    fields = [key for key in TICKER if key != "symbol"]
    for _ in range(rng.choice([0, 0, 1, 2])):
        ticker[rng.choice(fields)] = rng.choice(TICKER_JUNK)
    return ticker


# ----------------------------- monitor inputs --------------------------------


def tape(seed: str, i: int) -> tuple[str, list[tuple[float, float]]]:
    """(kind, [(timestamp, liquidity)]) at real poll timing: an interval plus the request."""
    rng = random.Random(f"{seed}:tape:{i}")
    n = rng.choice([40, 80, 160, 300])
    interval = rng.choice([5.0, 5.0, 5.0, 3.0, 8.0])
    exact = rng.random() < 0.15                 # some on an exact grid, as the old tests assumed
    t, level = 0.0, rng.choice([1_000.0, 50_000.0, 2_000_000.0])
    kind = rng.choice(["calm", "step", "steps", "bleed", "bump_then_fall", "v", "noisy_bleed", "staircase", "pull"])
    drop_at = rng.randrange(5, max(6, n - 5))
    out: list[tuple[float, float]] = []
    for k in range(n):
        if k:
            t += interval if exact else interval + rng.uniform(0.05, 0.64)
            if not exact and rng.random() < 0.03:            # failed polls: a gap of a few intervals
                t += interval * rng.choice([1, 2, 3, 8])
        noise = 1.0 + rng.uniform(-0.004, 0.004)
        if kind == "step" and k == drop_at:
            level *= 1 - rng.choice([0.05, 0.12, 0.2, 0.21, 0.3, 0.45, 0.6])
        elif kind == "steps" and drop_at <= k < drop_at + rng.choice([2, 3, 6]):
            level *= 1 - rng.choice([0.05, 0.1, 0.2, 0.25])
        elif kind == "bleed" and k >= drop_at:
            level *= 1 - rng.choice([0.001, 0.003, 0.006, 0.012])
        elif kind == "noisy_bleed" and k >= drop_at:
            level *= 1 - rng.uniform(-0.01, 0.022)
        elif kind == "bump_then_fall":
            if k == drop_at:
                level *= 1 + rng.choice([0.1, 0.3, 0.6])
            elif k > drop_at:
                level *= 1 - rng.choice([0.004, 0.01, 0.02])
        elif kind == "v":
            if drop_at <= k < drop_at + 12:
                level *= 0.975
            elif drop_at + 12 <= k < drop_at + 24:
                level *= 1.02
        elif kind == "staircase" and k >= drop_at and (k - drop_at) % rng.choice([6, 11, 12, 13]) == 0:
            level *= 1 - rng.choice([0.04, 0.08, 0.11, 0.16])
        elif kind == "pull" and k == drop_at:
            level *= rng.choice([0.0, 0.05, 0.49, 0.5, 0.51])
        out.append((round(t, 3), max(0.0, level * noise)))
    return kind, out


# ----------------------------- one version, in its own process ---------------


def _separate_falls(rng: random.Random) -> tuple[list[tuple[float, float]], list[int]]:
    """A tape with two or three falls far enough apart for the alert of one to have gone
    before the next: (readings, the polls the falls are on)."""
    t, level = 0.0, rng.choice([1_000.0, 50_000.0, 2_000_000.0])
    falls, at = [], rng.randrange(8, 20)
    for _ in range(rng.choice([2, 2, 3])):
        falls.append(at)
        at += rng.randrange(25, 45)
    out: list[tuple[float, float]] = []
    for k in range(falls[-1] + rng.randrange(20, 40)):
        if k:
            t += 5.0 + rng.uniform(0.05, 0.64)
        if k in falls:
            level *= rng.choice([0.79, 0.76, 0.7])
        out.append((round(t, 3), level * (1.0 + rng.uniform(-0.004, 0.004))))
    return out, falls


def outage_case(seed: str, i: int) -> tuple[list[tuple[float, float]], dict[str, list[tuple[int, int]]]]:
    """A tape, and for each of two channels the stretches (first poll, how many) it is down for.

    Half the tapes are the ones above; the other half have several separate falls,
    so that a second alert can meet a channel that is down again.
    """
    rng = random.Random(f"{seed}:outage:{i}")
    falls: list[int] = []
    if rng.random() < 0.5:
        readings = tape(seed, i)[1]
    else:
        readings, falls = _separate_falls(rng)
    down: dict[str, list[tuple[int, int]]] = {}
    for name in ("push", "second"):
        stretches = []
        for _ in range(rng.choice([1, 1, 2, 3])):
            if falls and rng.random() < 0.6:
                start = max(0, rng.choice(falls) - rng.randrange(0, 3))
            else:
                start = rng.randrange(len(readings))
            stretches.append((start, rng.choice([1, 2, 3, 4, 5, 8, 13, 20, 60])))
        down[name] = stretches
    return readings, down


def _refuse_network() -> None:
    import socket

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the comparison must not use the network")

    setattr(socket.socket, "connect", refuse)
    setattr(socket, "getaddrinfo", refuse)


# The moment the generated pools are "created" before. Both versions are given this
# as the present, so that the result does not depend on the day the script is run.
NOW_MS = 1_798_000_000_000


def _work_scans(seed: str, n: int) -> None:
    from datetime import datetime, timezone

    from memecheck.common import analyzers, jupiter
    from memecheck.scanner import runner

    moment = datetime.fromtimestamp(NOW_MS / 1000, timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return moment

    current: dict[str, Any] = {}
    # the present, and the four places an answer comes from, replaced in this process only
    setattr(analyzers, "datetime", Frozen)
    setattr(runner, "fetch_dex_pairs", lambda addr, forced=None: current["dex"])
    setattr(runner, "fetch_rugcheck", lambda addr: current["rug"])
    setattr(runner, "fetch_honeypot", lambda addr, cid: current["hp"])
    setattr(jupiter, "get_json", lambda url, timeout=10: current["jupiter"])
    for i in range(n):
        case = scan_case(seed, i)
        current.update(case)
        record: dict[str, Any] = {"i": i}
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                result, code = runner.run_token(case["addr"], None, True, case["buy"])
            record.update(verdict=str(result.get("verdict")), code=code, flags=len(result.get("flags") or []))
        except Exception as e:  # noqa: BLE001 — 0.7.2 raises on many of these; that is a result
            record.update(crash=type(e).__name__)
        print(json.dumps(record))


def _work_pools(seed: str, n: int) -> None:
    from memecheck.common import sources

    current: dict[str, Any] = {}
    setattr(sources, "get_json", lambda url, timeout=15: {"pairs": current["pairs"]})
    for i in range(n):
        current["pairs"] = copy.deepcopy(pools_case(seed, i))
        record: dict[str, Any] = {"i": i}
        try:
            primary, same_chain, error = sources.fetch_dexscreener(EVM, None)
            if primary is None:
                record.update(error=str(error)[:40])
            else:
                record.update(first=primary.get("pairAddress"), chain=str(primary.get("chainId")),
                              order=[pair.get("pairAddress") for pair in same_chain])
        except Exception as e:  # noqa: BLE001
            record.update(crash=type(e).__name__)
        print(json.dumps(record))


def _read_screen(text: str) -> dict[str, Any]:
    """The verdict, the number of flags and whether a plan was printed, from a command's text output."""
    verdict = next((line.split("Verdict:", 1)[1].strip() for line in text.splitlines()
                    if line.startswith("Verdict:")), None)
    listed = text.split("RED FLAGS", 1)[-1].split("Verdict:", 1)[0]
    flags = sum(1 for line in listed.splitlines() if line.lstrip().startswith("[!]"))
    return {"verdict": verdict, "flags": flags, "plan": "TRADE PLAN" in text}


def _record_of_run(printed: str, as_json: bool, code: Any, screen_key: Optional[str] = None) -> dict[str, Any]:
    """What a `prep`, `cex-prep` or `scan` run said, read from what it printed."""
    if not printed.strip():
        return {"crash": "no verdict printed", "exit": code}
    if as_json:
        payload = json.loads(printed)
        screen = (payload.get(screen_key) or {}) if screen_key else payload
        verdict = screen.get("verdict") if screen_key else payload.get("verdict")
        flags = screen.get("flags") if screen_key else (payload.get("scan") or payload).get("flags")
        seen = {"verdict": verdict, "flags": len(flags or []), "plan": "plan" in payload}
    else:
        seen = _read_screen(printed)
    if seen["verdict"] is None:
        return {"crash": "no verdict printed", "exit": code}
    return {"verdict": str(seen["verdict"]), "code": 0, "exit": code, "flags": seen["flags"], "plan": seen["plan"]}


def _work_preps(seed: str, n: int) -> None:
    from datetime import datetime, timezone

    from memecheck import cli
    from memecheck.common import analyzers, jupiter
    from memecheck.scanner import runner

    moment = datetime.fromtimestamp(NOW_MS / 1000, timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return moment

    current: dict[str, Any] = {}
    setattr(analyzers, "datetime", Frozen)
    setattr(runner, "fetch_dex_pairs", lambda addr, forced=None: current["dex"])
    setattr(runner, "fetch_rugcheck", lambda addr: current["rug"])
    setattr(runner, "fetch_honeypot", lambda addr, cid: current["hp"])
    setattr(jupiter, "get_json", lambda url, timeout=10: current["jupiter"])
    for i in range(n):
        case = scan_case(seed, i)
        current.update(case)
        as_json, force = run_style(seed, i)
        args = argparse.Namespace(cmd="prep", address=case["addr"], chain=None, symbol=None, hold_hours=24.0,
                                  force=force, as_json=as_json, **prep_numbers(seed, i))
        record: dict[str, Any] = {"i": i}
        printed = io.StringIO()
        try:
            with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(io.StringIO()):
                code = cli._run_prep(args)
        except Exception as e:  # noqa: BLE001 — 0.7.2 raises on numbers it cannot plan with
            record.update(crash=type(e).__name__)
        else:
            record.update(_record_of_run(printed.getvalue(), as_json, code))
        print(json.dumps(record))


def _work_e2e(seed: str, n: int) -> None:
    import urllib.error
    import urllib.request
    from datetime import datetime, timezone

    table: list[list[Any]] = []

    class Answer:
        status = 200

        def __init__(self, body: str) -> None:
            self._body = body.encode("utf-8")

        def read(self, n: int = -1) -> bytes:
            return self._body

        def __enter__(self) -> "Answer":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    def urlopen(request: Any, timeout: Any = None, *args: Any, **kwargs: Any) -> Any:
        url = getattr(request, "full_url", str(request))
        for part, answer in table:
            if part in url:
                if isinstance(answer, int):
                    raise urllib.error.HTTPError(url, answer, "error", {}, io.BytesIO(b""))  # type: ignore[arg-type]
                return Answer(json.dumps(answer))
        raise urllib.error.HTTPError(url, 404, "not found", {}, io.BytesIO(b""))  # type: ignore[arg-type]

    setattr(urllib.request, "urlopen", urlopen)     # the one place either version reaches the network through

    from memecheck import cli
    from memecheck.common import analyzers

    moment = datetime.fromtimestamp(NOW_MS / 1000, timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return moment

    setattr(analyzers, "datetime", Frozen)
    for i in range(n):
        case = e2e_case(seed, i)
        table[:] = case["table"]
        record: dict[str, Any] = {"i": i}
        printed = io.StringIO()
        code: Any = 0
        try:
            with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(io.StringIO()):
                try:
                    cli.main(list(case["argv"]))
                except SystemExit as stop:
                    code = stop.code
        except BaseException as e:  # noqa: BLE001 — a RecursionError is a result too
            record.update(crash=type(e).__name__)
        else:
            record.update(_record_of_run(printed.getvalue(), False, code))
        print(json.dumps(record))


def _work_polls(seed: str, n: int) -> None:
    import asyncio
    import dataclasses

    from memecheck.monitor import runner
    from memecheck.monitor import source as source_mod
    from memecheck.monitor.action.alert import AlertChannel, AlertDispatcher, DispatchResult
    from memecheck.monitor.decision import Decider
    from memecheck.monitor.source import LiquiditySource

    severity = {"ALERT": 1, "EXECUTE": 2}
    pool = source_mod._ResolvedPool(chain="ethereum", pair_address="0xpool", base_symbol="T", quote_symbol="Q",
                                    dex_id="uniswap")
    gap = getattr(source_mod, "SourceGap", None)        # 0.7.2 has none: a failed poll left no trace

    class Direct(AlertDispatcher):
        async def dispatch(self, decision: Any, event: Any, header: Any, only: Any = None) -> Any:
            return [ch.send_sync(decision, event, header) for ch in self._channels
                    if only is None or ch.name in only]

    for i in range(n):
        polls = polls_case(seed, i)
        tick = [0]
        got: list[list[int]] = []
        read: list[Any] = []                            # the liquidity each poll was read as

        class Push(AlertChannel):
            name = "push"

            def send_sync(self, decision: Any, event: Any, header: Any) -> Any:
                if decision.action in severity:
                    got.append([tick[0], severity[decision.action]])
                return DispatchResult(channel="push", ok=True, detail="")

        class Polls(LiquiditySource):
            async def stream(self) -> Any:
                failed, last = 0, None
                for k, pair in enumerate(polls):
                    at = 1000.0 + 5.3 * k
                    tick[0] = k
                    event = source_mod._event_from_pair(pair, pool)
                    read.append(None if event is None else event.liquidity_usd)
                    if event is None:
                        failed += 1
                        if gap is not None:
                            yield gap(ts=at, consecutive_failures=failed, error="poll error: could not derive reserves",
                                      seconds_since_last_reading=(at - last) if last is not None else None)
                        continue
                    failed, last = 0, at
                    yield dataclasses.replace(event, ts=at)

        record: dict[str, Any] = {"i": i}
        try:
            asyncio.run(runner.run_monitor(Polls(), decider=Decider(), alerts=Direct([Push()]), print_each_tick=False))
            record.update(got=got, infinite=[k for k, liq in enumerate(read) if liq is not None and not (-INF < liq < INF)])
        except Exception as e:  # noqa: BLE001 — 0.7.2 ends on a liquidity block that is not an object
            record.update(crash=type(e).__name__)
        print(json.dumps(record))


RULES = {"is extreme": "funding", "pays": "funding against the side", "basis": "basis", "open interest dropped": "open interest"}


def _work_tickers(seed: str, n: int) -> None:
    from memecheck.monitor import cex_runner, cex_source

    setattr(cex_source, "fetch_cex_ticker", lambda symbol: dict(TICKER))
    source = cex_source.CexPerpPollSource("XRP")
    for i in range(n):
        record: dict[str, Any] = {"i": i}
        polls, side = ticker_case(seed, i)
        try:
            state = cex_runner.CexState()
            said: list[list[str]] = []
            for ticker in polls:
                event = source._event_from_ticker(ticker)
                if event is None:
                    said.append([])             # no reading: both versions log it and go on
                    continue
                state.add(event)
                decision = cex_runner._decide_cex(state, side=side)
                reason = (decision.reason or "") if decision.action == "ALERT" else ""
                said.append(sorted(name for words, name in RULES.items() if words in reason))
            record.update(said=said)
        except Exception as e:  # noqa: BLE001
            record.update(crash=type(e).__name__)
        print(json.dumps(record))


def _work_cex_preps(seed: str, n: int) -> None:
    from memecheck import cli
    from memecheck.common import cex_health, mmr_tiers

    current: dict[str, Any] = {}
    setattr(cex_health, "fetch_cex_ticker", lambda symbol: current["ticker"])
    if hasattr(mmr_tiers, "fetch_kraken_schedule"):         # read live in this version: here the built-in copy
        setattr(mmr_tiers, "fetch_kraken_schedule", lambda symbol: None)
    for i in range(n):
        current["ticker"] = cex_prep_ticker(seed, i)
        numbers = {key: value for key, value in prep_numbers(seed, i).items() if key != "funding"}
        as_json, force = run_style(seed, i)
        args = argparse.Namespace(cmd="cex-prep", symbol="XRP", hold_hours=24.0, force=force, as_json=as_json, **numbers)
        record: dict[str, Any] = {"i": i}
        printed = io.StringIO()
        try:
            with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(io.StringIO()):
                code = cli._run_cex_prep(args)
        except Exception as e:  # noqa: BLE001 — 0.7.2 raises on numbers it cannot plan with
            record.update(crash=type(e).__name__)
        else:
            record.update(_record_of_run(printed.getvalue(), as_json, code, screen_key="cex_check"))
        print(json.dumps(record))


def _work_outages(seed: str, n: int) -> None:
    import asyncio

    from memecheck.monitor import runner
    from memecheck.monitor.action.alert import AlertChannel, AlertDispatcher, DispatchResult
    from memecheck.monitor.decision import Decider
    from memecheck.monitor.source import LiquidityEvent, LiquiditySource

    severity = {"ALERT": 1, "EXECUTE": 2}

    class Direct(AlertDispatcher):
        """Sends in the caller's own thread, so that a whole tape can run without waiting."""

        async def dispatch(self, decision: Any, event: Any, header: Any, only: Any = None) -> Any:
            return [ch.send_sync(decision, event, header) for ch in self._channels
                    if only is None or ch.name in only]

    for i in range(n):
        readings, down = outage_case(seed, i)
        tick = [0]
        got: dict[str, list[list[int]]] = {name: [] for name in down}
        said = [0] * len(readings)                      # what the rules said on each poll

        def channel(name: str) -> Any:
            class Push(AlertChannel):
                def send_sync(self, decision: Any, event: Any, header: Any) -> Any:
                    up = not any(start <= tick[0] < start + length for start, length in down[name])
                    if up and decision.action in severity:
                        got[name].append([tick[0], severity[decision.action]])
                    return DispatchResult(channel=name, ok=up, detail="")

            Push.name = name
            return Push()

        class Listening(Decider):
            def decide(self, state: Any) -> Any:
                decision = super().decide(state)
                said[tick[0]] = max(said[tick[0]], severity.get(decision.action, 0))
                return decision

        class Tape(LiquiditySource):
            async def stream(self) -> Any:
                for k, (ts, liq) in enumerate(readings):
                    tick[0] = k
                    yield LiquidityEvent(ts=ts, base_reserve=0.0, quote_reserve=0.0, quote_price_usd=1.0,
                                         liquidity_usd=liq, price_usd=1.0, source="tape")

        asyncio.run(runner.run_monitor(Tape(), decider=Listening(), alerts=Direct([channel(name) for name in down]),
                                       print_each_tick=False))
        print(json.dumps({"i": i, "got": got, "said": said}))


def _work_tapes(seed: str, n: int) -> None:
    from memecheck.monitor.decision import Decider
    from memecheck.monitor.source import LiquidityEvent
    from memecheck.monitor.state import MonitorState

    severity = {"NONE": 0, "ALERT": 1, "EXECUTE": 2}
    for i in range(n):
        kind, readings = tape(seed, i)
        state, decider = MonitorState(), Decider()
        said = []
        for ts, liq in readings:
            state.add(LiquidityEvent(ts=ts, base_reserve=0.0, quote_reserve=0.0, quote_price_usd=1.0,
                                     liquidity_usd=liq, price_usd=1.0, source="tape"))
            said.append(severity[decider.decide(state).action])
        print(json.dumps({"i": i, "kind": kind, "said": said}))


WORKERS = {"scans": _work_scans, "pools": _work_pools, "preps": _work_preps, "e2e": _work_e2e, "tapes": _work_tapes,
           "outages": _work_outages, "polls": _work_polls, "tickers": _work_tickers, "cex-preps": _work_cex_preps}


def _run_version(root: Path, what: str, seed: str, n: int) -> list[dict[str, Any]]:
    # `prep` keeps a journal under the home folder. The run gets a home of its own.
    with tempfile.TemporaryDirectory() as home:
        done = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), "--worker", what, "--root", str(root),
             "--seed", seed, "--n", str(n)],
            capture_output=True, text=True, env={**os.environ, "HOME": home, "USERPROFILE": home},
        )
    if done.returncode != 0:
        raise SystemExit(f"the run of {root} failed:\n{done.stderr[-2000:]}")
    records = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
    if len(records) != n:
        raise ValueError(f"{root} returned {len(records)} {what}, expected {n}")
    return records


# ----------------------------- comparing --------------------------------------

OLD_CLASSES = ["HONEYPOT", "HARD PASS", "RISKY", "clean", "traceback"]
NEW_CLASSES = ["HONEYPOT", "HARD PASS", "RISKY", "INCOMPLETE", "NO DATA", "clean", "traceback"]
# How firmly a verdict stops a purchase. `prep` refuses on NO DATA as it does on HARD PASS.
RANK = {"clean": 0, "INCOMPLETE": 1, "RISKY": 2, "NO DATA": 3, "HARD PASS": 3, "HONEYPOT": 4}


def verdict_class(record: dict[str, Any]) -> str:
    if "crash" in record:
        return "traceback"
    verdict = record["verdict"]
    for name in ("HONEYPOT", "HARD PASS", "RISKY", "NO DATA", "INCOMPLETE"):
        if verdict.startswith(name):
            return name
    return "NO DATA" if record["code"] == 3 else "clean"


def _paired(
    old: list[dict[str, Any]], new: list[dict[str, Any]], kind: str,
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Never let zip silently omit a missing result or compare unrelated inputs."""
    if len(old) != len(new):
        raise ValueError(f"Different {kind} counts: {len(old)} versus {len(new)}")
    for i, (o, n) in enumerate(zip(old, new)):
        if o["i"] != i or n["i"] != i:
            raise ValueError(f"Mismatched {kind} at position {i}")
        yield o, n


def compare_scans(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    table: collections.Counter = collections.Counter()
    milder: dict[tuple[str, str], list[int]] = collections.defaultdict(list)
    fewer_flags: list[int] = []
    unverdicted_now_clean: list[int] = []
    for o, n in _paired(old, new, "scan"):
        was, now = verdict_class(o), verdict_class(n)
        table[(was, now)] += 1
        if now == "traceback":
            milder[(was, now)].append(o["i"])
        elif was == "traceback":
            if now == "clean":
                unverdicted_now_clean.append(o["i"])
        elif RANK[now] < RANK[was] or (was == "HONEYPOT" and now != "HONEYPOT"):
            milder[(was, now)].append(o["i"])
        elif n["flags"] < o["flags"]:
            fewer_flags.append(o["i"])
    print(f"SCANS: {len(old)} generated answers.  Rows: the verdict of 0.7.2.  Columns: the verdict now.")
    print(" " * 11 + "".join(f"{name:>12s}" for name in NEW_CLASSES))
    for was in OLD_CLASSES:
        print(f"{was:>11s}" + "".join(f"{table.get((was, now), 0):>12d}" for now in NEW_CLASSES))
    failures = sum(len(v) for v in milder.values()) + len(fewer_flags)

    def describe(i: int) -> str:
        case = scan_case(seed, i)
        return (f"    case {i} ({'Solana' if case['addr'] == SOL else 'EVM'}) changed {case['changed']} | "
                f"0.7.2: {old[i].get('verdict', old[i].get('crash'))!s:.24} | now: {new[i].get('verdict', new[i].get('crash'))!s:.24}")

    for (was, now), cases in sorted(milder.items()):
        print(f"MILDER NOW: {was} -> {now}: {len(cases)} cases")
        for i in cases[:show]:
            print(describe(i))
    if fewer_flags:
        print(f"FEWER FLAGS NOW, same or higher verdict: {len(fewer_flags)} cases")
        for i in fewer_flags[:show]:
            print(describe(i))
    print(f"flagged or refused less than under 0.7.2: {failures}")
    print(f"0.7.2 ended in a traceback, no flag now: {len(unverdicted_now_clean)}"
          " (no prior verdict to compare)")
    for i in unverdicted_now_clean[:show]:
        print(describe(i))
    return failures


def compare_tapes(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> int:
    def first(said: list[int], level: int) -> Optional[int]:
        return next((k for k, s in enumerate(said) if s >= level), None)

    lower = ticks = 0
    tally: dict[str, collections.Counter] = {"an alert or more": collections.Counter(), "EXECUTE": collections.Counter()}
    for o, n in _paired(old, new, "tape"):
        if len(o["said"]) != len(n["said"]):
            raise ValueError(f"Different tick counts for tape {o['i']}")
        for was, now in zip(o["said"], n["said"]):
            ticks += 1
            lower += now < was
        for level, name in ((1, "an alert or more"), (2, "EXECUTE")):
            a, b = first(o["said"], level), first(n["said"], level)
            if a is None and b is None:
                key = "neither"
            elif a is None:
                key = "now only"
            elif b is None:
                key = "NEVER NOW"
            else:
                key = "earlier now" if b < a else ("same tick" if b == a else "LATER NOW")
            tally[name][key] += 1
    print(f"\nMONITOR RULES: {len(old)} tapes, {ticks} ticks.  When each version first says:")
    order = ["same tick", "earlier now", "now only", "neither", "LATER NOW", "NEVER NOW"]
    for name, counts in tally.items():
        print(f"  {name:>17s}: " + ", ".join(f"{key} {counts.get(key, 0)}" for key in order))
    print(f"ticks on which the rules say less than under 0.7.2: {lower}")
    return lower + sum(counts.get("LATER NOW", 0) + counts.get("NEVER NOW", 0) for counts in tally.values())


def compare_pools(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    same = no_prior = 0
    different: list[int] = []
    for o, n in _paired(old, new, "pool list"):
        if "crash" in o or "error" in o:
            no_prior += 1
        elif (o["first"], o["chain"], o["order"]) == (n.get("first"), n.get("chain"), n.get("order")):
            same += 1
        else:
            different.append(o["i"])
    print(f"\nPOOLS: {len(old)} lists of pools, through each version's own sorting and choice of chain.")
    print(f"  same pool first, same chain, same order: {same}; 0.7.2 ended in a traceback: {no_prior} "
          f"(no prior choice to compare); ANOTHER POOL OR ORDER NOW: {len(different)}")
    for i in different[:show]:
        figures = [(pair.get("chainId"), pair.get("liquidity")) for pair in pools_case(seed, i)]
        print(f"    case {i}: {figures!r:.150} | 0.7.2: {old[i].get('order')} | now: "
              f"{new[i].get('order', new[i].get('crash', new[i].get('error')))}")
    return len(different)


def _lost_in_a_gated_run(o: dict[str, Any], n: dict[str, Any], forced: bool, rank: Any) -> Optional[str]:
    """What a `prep`-like run says less than it did, in words; None when it says no less.

    The verdict and the number of flags of the screen, a plan printed where 0.7.2
    refused one, and the exit code of a refusal. The exit code of a run that was
    forced, or of a plan that 0.7.2 called DANGER, is the plan's and not compared.
    """
    if "crash" in n:
        return f"{o['verdict']:.9} -> {n['crash']}"
    was, now = rank(o), rank(n)
    if now < was or (o["verdict"].startswith("HONEYPOT") and not n["verdict"].startswith("HONEYPOT")):
        return f"{o['verdict']:.9} -> {n['verdict']:.10}"
    if n["flags"] < o["flags"]:
        return "fewer flags"
    if n["plan"] and not o["plan"]:
        return "a plan printed where 0.7.2 printed none"
    refusal = o["verdict"].startswith(("HONEYPOT", "HARD PASS"))
    if refusal and not forced and o["exit"] == 2 and n["exit"] != 2:
        return f"a refusal with exit code {n['exit']} for 2"
    if o["verdict"].startswith("HONEYPOT") and o["exit"] == 2 and n["exit"] != 2:
        return f"a HONEYPOT with exit code {n['exit']} for 2"
    return None


def _scan_rank(record: dict[str, Any]) -> int:
    return RANK[verdict_class(record)]


def compare_preps(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    held = no_prior = 0
    lost: dict[str, list[int]] = collections.defaultdict(list)
    for o, n in _paired(old, new, "prep"):
        if "crash" in o:
            no_prior += 1
            continue
        what = _lost_in_a_gated_run(o, n, run_style(seed, o["i"])[1], _scan_rank)
        if what is None:
            held += 1
        else:
            lost[what].append(o["i"])
    failures = sum(len(cases) for cases in lost.values())
    print(f"\nPREP: {len(old)} runs, the scan answers above with a plan asked for next to them, in text and in JSON.")
    print(f"  the scan's verdict and flags as before or stronger, a refusal still exit code 2: {held}; "
          f"0.7.2 ended in a traceback: {no_prior} (no prior verdict to compare); LESS NOW: {failures}")
    for what, cases in sorted(lost.items()):
        print(f"  LESS NOW ({what}): {len(cases)} runs")
        for i in cases[:show]:
            print(f"    case {i} numbers {prep_numbers(seed, i)} style {run_style(seed, i)} | 0.7.2: "
                  f"{old[i].get('verdict')!s:.24} {old[i].get('flags')} flags exit {old[i].get('exit')} | now: "
                  f"{new[i].get('verdict', new[i].get('crash'))!s:.24} {new[i].get('flags')} flags exit {new[i].get('exit')}")
    return failures


def compare_e2e(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    held = no_prior = 0
    kinds: collections.Counter = collections.Counter()
    lost: dict[str, list[int]] = collections.defaultdict(list)
    for o, n in _paired(old, new, "run"):
        if "crash" in o:
            no_prior += 1
            continue
        kinds[e2e_case(seed, o["i"])["kind"]] += 1
        what = _lost_in_a_gated_run(o, n, False, _scan_rank)
        if what is None:
            held += 1
        else:
            lost[what].append(o["i"])
    failures = sum(len(cases) for cases in lost.values())
    print(f"\nEND TO END: {len(old)} runs of `scan` and `prep` with only the HTTP request replaced.")
    print("  compared: " + ", ".join(f"{name} {kinds[name]}" for name in ("figures", "gecko", "chains", "options")))
    print(f"  verdict and flags as before or stronger: {held}; 0.7.2 ended in a traceback: {no_prior} "
          f"(no prior verdict to compare); LESS END TO END NOW: {failures}")
    for what, cases in sorted(lost.items()):
        print(f"  LESS END TO END NOW ({what}): {len(cases)} runs")
        for i in cases[:show]:
            case = e2e_case(seed, i)
            print(f"    case {i} ({case['kind']}) {' '.join(case['argv'][:1] + case['argv'][2:])} | 0.7.2: "
                  f"{old[i].get('verdict')!s:.24} {old[i].get('flags')} flags exit {old[i].get('exit')} | now: "
                  f"{new[i].get('verdict', new[i].get('crash'))!s:.24} {new[i].get('flags')} flags exit {new[i].get('exit')}")
    return failures


def compare_tickers(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    polls = raised = still = no_prior = 0
    lower: list[int] = []
    for o, n in _paired(old, new, "ticker sequence"):
        if "crash" in o:
            no_prior += 1
            continue
        if "crash" in n or len(n["said"]) != len(o["said"]):
            lower.append(o["i"])
            continue
        for was, now in zip(o["said"], n["said"]):
            polls += 1
            raised += len(was)
            still += len(set(was) & set(now))
        if any(set(was) - set(now) for was, now in zip(o["said"], n["said"])):
            lower.append(o["i"])
    print(f"\nEXCHANGE WATCH: {len(old)} sequences of three tickers, {polls} polls compared, rule by rule.")
    print(f"  rules that fired in 0.7.2: {raised}, of them firing on the same poll now: {still}; 0.7.2 ended in a "
          f"traceback: {no_prior} sequences (no prior result to compare); SEQUENCES THAT SAY LESS NOW: {len(lower)}")
    for i in lower[:show]:
        tickers, side = ticker_case(seed, i)
        odd = [{key: value for key, value in poll.items() if TICKER.get(key) != value} for poll in tickers]
        print(f"    case {i} side {side}: {odd!r:.150} | 0.7.2: {old[i].get('said')} | now: "
              f"{new[i].get('said', new[i].get('crash'))}")
    return len(lower)


def compare_cex_preps(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    levels = {"HARD PASS": 3, "RISKY": 2, "INCOMPLETE": 1}

    def rank(record: dict[str, Any]) -> int:
        return next((value for name, value in levels.items() if record["verdict"].startswith(name)), 0)

    held = no_prior = 0
    lost: dict[str, list[int]] = collections.defaultdict(list)
    for o, n in _paired(old, new, "cex-prep"):
        if "crash" in o:
            no_prior += 1
            continue
        what = _lost_in_a_gated_run(o, n, run_style(seed, o["i"])[1], rank)
        if what is None:
            held += 1
        else:
            lost[what].append(o["i"])
    failures = sum(len(cases) for cases in lost.values())
    print(f"\nCEX PREP: {len(old)} runs, a ticker with a plan asked for next to it, in text and in JSON.")
    print(f"  the screen's verdict and flags as before or stronger, a refusal still exit code 2: {held}; "
          f"0.7.2 ended in a traceback: {no_prior} (no prior verdict to compare); LESS IN CEX PREP NOW: {failures}")
    for what, cases in sorted(lost.items()):
        print(f"  LESS IN CEX PREP NOW ({what}): {len(cases)} runs")
        for i in cases[:show]:
            odd = {key: value for key, value in cex_prep_ticker(seed, i).items() if TICKER.get(key) != value}
            print(f"    case {i}: {odd!r:.110} numbers {prep_numbers(seed, i)} style {run_style(seed, i)} | 0.7.2: "
                  f"{old[i].get('verdict')!s:.14} {old[i].get('flags')} flags exit {old[i].get('exit')} | now: "
                  f"{new[i].get('verdict', new[i].get('crash'))!s:.14} {new[i].get('flags')} flags exit {new[i].get('exit')}")
    return failures


def compare_outages(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    """Two checks. When each channel first gets an alert, as for the rules. And every message:
    whenever 0.7.2 got one through to a channel, this version has to have got the same alert
    (or a stronger one) through to that channel by then, since that alert began.

    0.7.2 sent on every tick, this version once and then every five minutes, so the
    messages cannot be matched one to one. An alert "began" on the first poll after
    three in a row on which the rules of this version said less.
    """
    def first(got: list[list[int]], level: int) -> Optional[int]:
        return next((tick for tick, sent in got if sent >= level), None)

    tally: dict[str, collections.Counter] = {"an alert or more": collections.Counter(), "EXECUTE": collections.Counter()}
    messages = 0
    missing: list[tuple[int, str, int]] = []
    for o, n in _paired(old, new, "outage"):
        said = n["said"]
        for name, sent in o["got"].items():
            mine = n["got"].get(name, [])
            for level, label in ((1, "an alert or more"), (2, "EXECUTE")):
                a, b = first(sent, level), first(mine, level)
                if a is None and b is None:
                    key = "neither"
                elif a is None:
                    key = "now only"
                elif b is None:
                    key = "NEVER NOW"
                else:
                    key = "earlier now" if b < a else ("same tick" if b == a else "LATER NOW")
                tally[label][key] += 1
            through: dict[int, list[bool]] = {}
            for level in (1, 2):
                # for each poll: has this version got an alert of this level through to the channel since it began?
                delivered = {tick for tick, was in mine if was >= level}
                began, quiet, has_it = None, 3, False
                marks = []
                for k, now in enumerate(said):
                    if now >= level:
                        if quiet >= 3:
                            began, has_it = k, False
                        quiet = 0
                    else:
                        quiet += 1
                        if quiet >= 3:
                            began, has_it = None, False
                    has_it = has_it or (began is not None and k in delivered)
                    marks.append(has_it)
                through[level] = marks
            for tick, level in sent:
                messages += 1
                if not through[level][tick]:
                    missing.append((o["i"], name, tick))
    print(f"\nALERT DELIVERY: {len(old)} tapes, with two channels that are each down for parts of the run.  "
          "When a channel first gets:")
    order = ["same tick", "earlier now", "now only", "neither", "LATER NOW", "NEVER NOW"]
    for name, counts in tally.items():
        print(f"  {name:>17s}: " + ", ".join(f"{key} {counts.get(key, 0)}" for key in order))
    print(f"  messages 0.7.2 got through to a channel: {messages}; the alert was through to that channel by then "
          f"in this version too, in all but: {len(missing)} (NOT THROUGH BY THEN: {len(missing)})")
    for i, name, tick in missing[:show]:
        print(f"    tape {i}, channel {name}, poll {tick}: down for (first poll, polls) {outage_case(seed, i)[1][name]} | "
              f"0.7.2 got through on {[t for t, _ in old[i]['got'][name]][:8]} | now on {new[i]['got'].get(name)[:8]}")
    return len(missing) + sum(counts.get("LATER NOW", 0) + counts.get("NEVER NOW", 0) for counts in tally.values())


def compare_polls(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    """How `watch` reads a poll. The one difference that is on purpose is counted apart:
    0.7.2 took a liquidity of infinity for a reading (and for its baseline)."""
    def first(got: list[list[int]], level: int) -> Optional[int]:
        return next((tick for tick, sent in got if sent >= level), None)

    tally: collections.Counter = collections.Counter()
    no_prior = on_purpose = 0
    later: list[int] = []
    for o, n in _paired(old, new, "poll sequence"):
        if "crash" in o:
            no_prior += 1
            continue
        if "crash" in n:
            later.append(o["i"])
            continue
        worse = same = sooner = False
        for level in (1, 2):
            a, b = first(o["got"], level), first(n["got"], level)
            if a is not None and (b is None or b > a):
                worse = True
            elif a is not None and b == a:
                same = True
            elif b is not None and (a is None or b < a):
                sooner = True
        if worse and any(k <= max(first(o["got"], 1) or 0, first(o["got"], 2) or 0) for k in o["infinite"]):
            on_purpose += 1
        elif worse:
            later.append(o["i"])
        else:
            tally["the same poll" if same and not sooner else ("earlier or only now" if sooner else "no alert in either")] += 1
    print(f"\nWATCH READINGS: {len(old)} sequences of 14 pool polls, one to three figures in each not figures.")
    print("  first alert and first EXECUTE: " + ", ".join(f"{key} {tally.get(key, 0)}" for key in
          ("the same poll", "earlier or only now", "no alert in either"))
          + f"; 0.7.2 ended in a traceback: {no_prior}")
    print(f"  later or never now, after 0.7.2 took a liquidity of infinity for a reading (on purpose): {on_purpose}; "
          f"LATER OR NEVER NOW OTHERWISE: {len(later)}")
    for i in later[:show]:
        odd = [(k, poll) for k, poll in enumerate(polls_case(seed, i)) if poll.get("priceUsd") != "0.5"
               or poll.get("priceNative") != "0.0033" or not isinstance(poll.get("liquidity"), dict)]
        print(f"    case {i}: {odd!r:.170} | 0.7.2: {old[i]['got'][:4]} infinite at {old[i]['infinite']} | now: "
              f"{new[i].get('got', new[i].get('crash'))!r:.60}")
    return len(later)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--old", type=Path, help="folder holding the `memecheck` package of v0.7.2")
    parser.add_argument("--new", type=Path, default=Path(__file__).resolve().parents[1],
                        help="folder holding the `memecheck` package to check (default: this repository)")
    parser.add_argument("--cases", type=int, default=20_000, help="generated scans (default 20000)")
    parser.add_argument("--pools", type=int, default=20_000, help="generated lists of pools (default 20000)")
    parser.add_argument("--preps", type=int, default=5_000, help="generated prep runs (default 5000)")
    parser.add_argument("--e2e", type=int, default=6_000, help="runs of the command line end to end (default 6000)")
    parser.add_argument("--tapes", type=int, default=2_000, help="generated tapes (default 2000)")
    parser.add_argument("--outages", type=int, default=2_000, help="tapes with channels down (default 2000)")
    parser.add_argument("--polls", type=int, default=4_000, help="generated sequences of pool polls (default 4000)")
    parser.add_argument("--tickers", type=int, default=5_000, help="generated ticker sequences (default 5000)")
    parser.add_argument("--cex-preps", type=int, default=5_000, help="generated cex-prep runs (default 5000)")
    parser.add_argument("--seed", default="2026-12-28")
    parser.add_argument("--show", type=int, default=5, help="how many cases of each kind to print")
    parser.add_argument("--worker", choices=sorted(WORKERS), help=argparse.SUPPRESS)
    parser.add_argument("--root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--n", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker:
        sys.path.insert(0, str(args.root))
        _refuse_network()
        WORKERS[args.worker](args.seed, args.n)
        return 0

    if args.old is None:
        parser.error("--old is required: the folder that holds the `memecheck` package of v0.7.2")
    for root in (args.old, args.new):
        if not (root / "memecheck" / "__init__.py").is_file():
            parser.error(f"no memecheck package in {root}")
    def both(what: str, n: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return _run_version(args.old, what, args.seed, n), _run_version(args.new, what, args.seed, n)

    failures = 0
    if args.cases:
        failures += compare_scans(*both("scans", args.cases), args.seed, args.show)
    if args.pools:
        failures += compare_pools(*both("pools", args.pools), args.seed, args.show)
    if args.preps:
        failures += compare_preps(*both("preps", args.preps), args.seed, args.show)
    if args.e2e:
        failures += compare_e2e(*both("e2e", args.e2e), args.seed, args.show)
    if args.tapes:
        failures += compare_tapes(*both("tapes", args.tapes))
    if args.outages:
        failures += compare_outages(*both("outages", args.outages), args.seed, args.show)
    if args.polls:
        failures += compare_polls(*both("polls", args.polls), args.seed, args.show)
    if args.tickers:
        failures += compare_tickers(*both("tickers", args.tickers), args.seed, args.show)
    if args.cex_preps:
        failures += compare_cex_preps(*both("cex-preps", args.cex_preps), args.seed, args.show)
    print("\n" + ("NEVER MILDER than 0.7.2 on these inputs." if not failures else f"{failures} FAILURES."))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
