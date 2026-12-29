#!/usr/bin/env python3
"""Run 0.7.2 and this version side by side and check that this one is never milder.

Version 0.8.0 changed how `scan` reads its sources and how `watch` measures a
fall. The rule it was held to: whatever 0.7.2 flagged or refused is still
flagged or refused, on any answer, however malformed. This script is that check.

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
    the plan sometimes ones no plan can be made of;
  * the monitor's rules: liquidity tapes at real poll timing (steps down,
    bleeds, bumps, gaps in the readings), tick by tick;
  * alert delivery: the same tapes with a channel that is down for part of the
    run, and the tick on which that channel first gets each alert;
  * `cex-watch`: sequences of exchange tickers with odd figures, poll by poll;
  * `cex-prep`: tickers that raise any number of the screen's flags, with a plan
    asked for next to them.

It exits 1 if a scan that 0.7.2 called HONEYPOT, HARD PASS or RISKY comes out
lower now, or with fewer flags (in `scan`, in `prep` or in `cex-prep`), if
another pool is scanned, if on any tick or poll the rules say less than they
did, or if a channel gets an alert later than it did or not at all. Where 0.7.2 ended in a
traceback there was no result to compare with; those cases are counted and
shown, not failed.

Not compared: how `watch` reads a pool poll. There the two versions differ on
purpose: a poll whose figures cannot be a pool's (a negative price, an infinite
one) is not a reading here (it is logged as failed, and three in a row raise an
alert), where 0.7.2 computed with it.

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


# ----------------------------- exchange tickers -------------------------------

TICKER = {"symbol": "PF_XRPUSD", "markPrice": 2.0, "indexPrice": 2.0, "fundingRate": 0.0, "fundingRatePrediction": 0.0,
          "openInterest": 1_000_000.0, "vol24h": 1_000_000.0, "bid": 1.999, "ask": 2.001, "change24h": 1.0}
TICKER_JUNK: list[Any] = [
    None, True, False, 0, 1, -1, 5, "x", "12.5", "", [], {}, [1], NAN, INF, -INF, 1e30, -1e30, "1e999", "-1e999",
    "true", "nan", "0", 0.0, 99.9, 1e-9, 1e308, 1e-320,
]


def ticker_case(seed: str, i: int) -> list[dict[str, Any]]:
    """Three polls of one contract; in one or two of them a field holds what it should not."""
    rng = random.Random(f"{seed}:ticker:{i}")
    polls = [dict(TICKER) for _ in range(3)]
    if rng.random() < 0.3:                      # a real move as well, so that there is something to lose
        polls[2]["openInterest"] = rng.choice([700_000.0, 850_000.0])
        polls[rng.randrange(3)]["fundingRate"] = rng.choice([0.0002, -0.0004, 0.00005])
    fields = [key for key in TICKER if key != "symbol"]
    for _ in range(rng.choice([1, 1, 2, 3])):
        polls[rng.randrange(3)][rng.choice(fields)] = rng.choice(TICKER_JUNK)
    return polls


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


def outage_case(seed: str, i: int) -> tuple[list[tuple[float, float]], int, int]:
    """A tape, and the polls (from which one, for how many) on which a push channel is down."""
    rng = random.Random(f"{seed}:outage:{i}")
    _kind, readings = tape(seed, i)
    start = rng.randrange(len(readings))
    return readings, start, rng.choice([1, 2, 3, 4, 5, 8, 13, 20, 60])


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
        args = argparse.Namespace(cmd="prep", address=case["addr"], chain=None, symbol=None, hold_hours=24.0,
                                  force=False, as_json=True, **prep_numbers(seed, i))
        record: dict[str, Any] = {"i": i}
        printed = io.StringIO()
        try:
            with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(io.StringIO()):
                code = cli._run_prep(args)
        except Exception as e:  # noqa: BLE001 — 0.7.2 raises on numbers it cannot plan with
            record.update(crash=type(e).__name__)
        else:
            if printed.getvalue().strip():
                payload = json.loads(printed.getvalue())
                record.update(verdict=str(payload.get("verdict")), code=0, exit=code,
                              flags=len((payload.get("scan") or {}).get("flags") or []))
            else:
                record.update(crash="no verdict printed", exit=code)
        print(json.dumps(record))


def _work_tickers(seed: str, n: int) -> None:
    from memecheck.monitor import cex_runner, cex_source

    setattr(cex_source, "fetch_cex_ticker", lambda symbol: dict(TICKER))
    source = cex_source.CexPerpPollSource("XRP")
    for i in range(n):
        record: dict[str, Any] = {"i": i}
        try:
            state, said = cex_runner.CexState(), []
            for ticker in ticker_case(seed, i):
                event = source._event_from_ticker(ticker)
                if event is None:
                    said.append(0)              # no reading: both versions log it and go on
                    continue
                state.add(event)
                said.append(1 if cex_runner._decide_cex(state).action == "ALERT" else 0)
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
        args = argparse.Namespace(cmd="cex-prep", symbol="XRP", hold_hours=24.0, force=False, as_json=True, **numbers)
        record: dict[str, Any] = {"i": i}
        printed = io.StringIO()
        try:
            with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(io.StringIO()):
                code = cli._run_cex_prep(args)
        except Exception as e:  # noqa: BLE001 — 0.7.2 raises on numbers it cannot plan with
            record.update(crash=type(e).__name__)
        else:
            if printed.getvalue().strip():
                screen = json.loads(printed.getvalue()).get("cex_check") or {}
                record.update(verdict=str(screen.get("verdict")), exit=code, flags=len(screen.get("flags") or []))
            else:
                record.update(crash="no verdict printed", exit=code)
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
        readings, down_from, down_for = outage_case(seed, i)
        tick = [0]
        got: list[list[int]] = []

        class Push(AlertChannel):
            name = "push"

            def send_sync(self, decision: Any, event: Any, header: Any) -> Any:
                up = not (down_from <= tick[0] < down_from + down_for)
                if up and decision.action in severity:
                    got.append([tick[0], severity[decision.action]])
                return DispatchResult(channel="push", ok=up, detail="")

        class Tape(LiquiditySource):
            async def stream(self) -> Any:
                for k, (ts, liq) in enumerate(readings):
                    tick[0] = k
                    yield LiquidityEvent(ts=ts, base_reserve=0.0, quote_reserve=0.0, quote_price_usd=1.0,
                                         liquidity_usd=liq, price_usd=1.0, source="tape")

        asyncio.run(runner.run_monitor(Tape(), decider=Decider(), alerts=Direct([Push()]), print_each_tick=False))
        print(json.dumps({"i": i, "got": got}))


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


WORKERS = {"scans": _work_scans, "pools": _work_pools, "preps": _work_preps, "tapes": _work_tapes,
           "outages": _work_outages, "tickers": _work_tickers, "cex-preps": _work_cex_preps}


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


def compare_preps(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    held = no_prior = 0
    lost: dict[str, list[int]] = collections.defaultdict(list)
    for o, n in _paired(old, new, "prep"):
        if "crash" in o:
            no_prior += 1
            continue
        was, now = verdict_class(o), verdict_class(n)
        if now == "traceback":
            lost[f"{was} -> {n['crash']}"].append(o["i"])
        elif RANK[now] < RANK[was] or (was == "HONEYPOT" and now != "HONEYPOT"):
            lost[f"{was} -> {now}"].append(o["i"])
        elif n["flags"] < o["flags"]:
            lost["fewer flags"].append(o["i"])
        elif was in ("HONEYPOT", "HARD PASS") and o["exit"] == 2 and n["exit"] != 2:
            lost[f"{was}: exit code {n['exit']} for 2"].append(o["i"])
        else:
            held += 1
    failures = sum(len(cases) for cases in lost.values())
    print(f"\nPREP: {len(old)} runs, the scan answers above with a plan asked for next to them.")
    print(f"  the scan's verdict and flags as before or stronger, a refusal still exit code 2: {held}; "
          f"0.7.2 ended in a traceback: {no_prior} (no prior verdict to compare); LESS NOW: {failures}")
    for what, cases in sorted(lost.items()):
        print(f"  LESS NOW ({what}): {len(cases)} runs")
        for i in cases[:show]:
            print(f"    case {i} numbers {prep_numbers(seed, i)} | 0.7.2: {old[i].get('verdict')!s:.24} "
                  f"{old[i].get('flags')} flags exit {old[i].get('exit')} | now: "
                  f"{new[i].get('verdict', new[i].get('crash'))!s:.24} {new[i].get('flags')} flags exit {new[i].get('exit')}")
    return failures


def compare_tickers(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    polls = alerted = still = no_prior = 0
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
            alerted += was
            still += was and now
        if any(now < was for was, now in zip(o["said"], n["said"])):
            lower.append(o["i"])
    print(f"\nEXCHANGE WATCH: {len(old)} sequences of three tickers, {polls} polls compared.")
    print(f"  polls on which 0.7.2 alerted: {alerted}, still an alert now: {still}; 0.7.2 ended in a traceback: "
          f"{no_prior} sequences (no prior result to compare); SEQUENCES THAT SAY LESS NOW: {len(lower)}")
    for i in lower[:show]:
        odd = [{key: value for key, value in poll.items() if TICKER.get(key) != value} for poll in ticker_case(seed, i)]
        print(f"    case {i}: {odd!r:.150} | 0.7.2: {old[i].get('said')} | now: {new[i].get('said', new[i].get('crash'))}")
    return len(lower)


def compare_cex_preps(old: list[dict[str, Any]], new: list[dict[str, Any]], seed: str, show: int) -> int:
    rank = {"HARD PASS": 3, "RISKY": 2, "INCOMPLETE": 1}

    def level(record: dict[str, Any]) -> int:
        return next((value for name, value in rank.items() if record["verdict"].startswith(name)), 0)

    held = no_prior = 0
    lost: dict[str, list[int]] = collections.defaultdict(list)
    for o, n in _paired(old, new, "cex-prep"):
        if "crash" in o:
            no_prior += 1
        elif "crash" in n:
            lost[n["crash"]].append(o["i"])
        elif level(n) < level(o):
            lost["a lower verdict"].append(o["i"])
        elif n["flags"] < o["flags"]:
            lost["fewer flags"].append(o["i"])
        elif level(o) == 3 and o["exit"] == 2 and n["exit"] != 2:
            lost[f"HARD PASS: exit code {n['exit']} for 2"].append(o["i"])
        else:
            held += 1
    failures = sum(len(cases) for cases in lost.values())
    print(f"\nCEX PREP: {len(old)} runs, a ticker with a plan asked for next to it.")
    print(f"  the screen's verdict and flags as before or stronger, a refusal still exit code 2: {held}; "
          f"0.7.2 ended in a traceback: {no_prior} (no prior verdict to compare); LESS IN CEX PREP NOW: {failures}")
    for what, cases in sorted(lost.items()):
        print(f"  LESS IN CEX PREP NOW ({what}): {len(cases)} runs")
        for i in cases[:show]:
            odd = {key: value for key, value in cex_prep_ticker(seed, i).items() if TICKER.get(key) != value}
            print(f"    case {i}: {odd!r:.110} numbers {prep_numbers(seed, i)} | 0.7.2: {old[i].get('verdict')!s:.14} "
                  f"{old[i].get('flags')} flags exit {old[i].get('exit')} | now: "
                  f"{new[i].get('verdict', new[i].get('crash'))!s:.14} {new[i].get('flags')} flags exit {new[i].get('exit')}")
    return failures


def compare_outages(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> int:
    def first(got: list[list[int]], level: int) -> Optional[int]:
        return next((tick for tick, sent in got if sent >= level), None)

    tally: dict[str, collections.Counter] = {"an alert or more": collections.Counter(), "EXECUTE": collections.Counter()}
    for o, n in _paired(old, new, "outage"):
        for level, name in ((1, "an alert or more"), (2, "EXECUTE")):
            a, b = first(o["got"], level), first(n["got"], level)
            if a is None and b is None:
                key = "neither"
            elif a is None:
                key = "now only"
            elif b is None:
                key = "NEVER NOW"
            else:
                key = "earlier now" if b < a else ("same tick" if b == a else "LATER NOW")
            tally[name][key] += 1
    print(f"\nALERT DELIVERY: {len(old)} tapes, with a channel that is down for part of each.  "
          "When that channel first gets:")
    order = ["same tick", "earlier now", "now only", "neither", "LATER NOW", "NEVER NOW"]
    for name, counts in tally.items():
        print(f"  {name:>17s}: " + ", ".join(f"{key} {counts.get(key, 0)}" for key in order))
    return sum(counts.get("LATER NOW", 0) + counts.get("NEVER NOW", 0) for counts in tally.values())


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--old", type=Path, help="folder holding the `memecheck` package of v0.7.2")
    parser.add_argument("--new", type=Path, default=Path(__file__).resolve().parents[1],
                        help="folder holding the `memecheck` package to check (default: this repository)")
    parser.add_argument("--cases", type=int, default=20_000, help="generated scans (default 20000)")
    parser.add_argument("--pools", type=int, default=20_000, help="generated lists of pools (default 20000)")
    parser.add_argument("--preps", type=int, default=5_000, help="generated prep runs (default 5000)")
    parser.add_argument("--tapes", type=int, default=2_000, help="generated tapes (default 2000)")
    parser.add_argument("--outages", type=int, default=2_000, help="tapes with a channel down (default 2000)")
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
    if args.tapes:
        failures += compare_tapes(*both("tapes", args.tapes))
    if args.outages:
        failures += compare_outages(*both("outages", args.outages))
    if args.tickers:
        failures += compare_tickers(*both("tickers", args.tickers), args.seed, args.show)
    if args.cex_preps:
        failures += compare_cex_preps(*both("cex-preps", args.cex_preps), args.seed, args.show)
    print("\n" + ("NEVER MILDER than 0.7.2 on these inputs." if not failures else f"{failures} FAILURES."))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
