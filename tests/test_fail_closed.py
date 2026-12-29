"""A check that did not run has cleared nothing.

Up to 0.7.2 the scanner printed "No automatic red flags" and exited 0 when its
sources did not answer, when an answer lacked the field a check reads, and when
the address was not a token at all. These tests pin the opposite.

The payloads are cut down from real answers (DexScreener, RugCheck's full report
and its summary, honeypot.is) fetched on 2026-12-28; no test touches the network.
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

import memecheck
from memecheck import cli
from memecheck.common import geckoterminal as gt_mod
from memecheck.common import http as http_mod
from memecheck.common import sources as sources_mod
from memecheck.common.analyzers import (
    analyze_dexscreener,
    analyze_honeypot,
    analyze_rugcheck,
    deepest_pool_locked_pct,
    honeypot_not_run,
    lp_locked_pct,
)
from memecheck.common.format import HUGE, booleans_as_figures, measure, number, obj, total
from memecheck.common.sources import _liq_of, fetch_dex_pairs, fetch_dexscreener, normalise_chain
from memecheck.common.verdict import (
    EXIT_CLEAN,
    EXIT_FLAGS,
    EXIT_HONEYPOT,
    EXIT_INCOMPLETE,
    HARD_PASS_FLAG_COUNT,
    LP_LOCKED_FLOOR_PCT,
    THIN_LIQ_USD,
    exit_code_for,
    is_incomplete,
    make_verdict,
)
from memecheck.scanner import runner as scanner_runner

EVM = "0x1111111111111111111111111111111111111111"
SOL = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
CLEAN = "No automatic red flags"


# ----------------------------- payload builders --------------------------


def pair(chain: str = "solana", dex: str = "raydium", usd: object = 500_000.0, **over) -> dict:
    """A DexScreener pair with every field the scanner reads, healthy by default."""
    out = {
        "chainId": chain,
        "dexId": dex,
        "pairAddress": "Pool" + chain,
        "baseToken": {"symbol": "TOK", "address": "base"},
        "quoteToken": {"symbol": "SOL", "address": "quote"},
        "priceUsd": "0.005",
        "priceNative": "0.00003",
        "liquidity": {"usd": usd, "base": 1e8, "quote": 1500.0},
        "marketCap": 5_000_000,
        "volume": {"h24": 800_000},
        "txns": {"h24": {"buys": 900, "sells": 800}},
        "pairCreatedAt": 1_600_000_000_000,
    }
    out.update(over)
    return out


def rug_report(**over) -> dict:
    """RugCheck's full report: authorities (twice), pools with dollar figures, holders, risks."""
    out = {
        "score": 1, "score_normalised": 1, "rugged": False, "risks": [],
        "mintAuthority": None, "freezeAuthority": None,
        "token": {"mintAuthority": None, "freezeAuthority": None, "supply": 1, "decimals": 6},
        "markets": [{"marketType": "raydium", "lp": {
            "lpLockedPct": 99.7, "lpLockedUSD": 99_700.0, "baseUSD": 50_000.0, "quoteUSD": 50_000.0}}],
        "topHolders": [{"pct": 2.0, "insider": False} for _ in range(10)],
    }
    out.update(over)
    return out


def rug_summary(**over) -> dict:
    """What RugCheck's /report/summary carries: no authorities, no pools, no holders."""
    out = {"tokenProgram": "Tokenkeg", "tokenType": "", "risks": [], "score": 1,
           "score_normalised": 1, "lpLockedPct": 90.4}
    out.update(over)
    return out


def honeypot_ok(**over) -> dict:
    out = {
        "honeypotResult": {"isHoneypot": False},
        "simulationSuccess": True,
        "simulationResult": {"buyTax": 0, "sellTax": 0, "transferTax": 0},
        "contractCode": {"openSource": True, "rootOpenSource": True, "isProxy": False},
        "flags": [],
        "chain": {"id": "1", "name": "Ethereum"},
    }
    out.update(over)
    return out


def scan(monkeypatch, addr, dex, rug=None, hp=None, chain=None, **kwargs):
    """run_token with every fetch replaced. `dex` is (primary, pairs, error)."""
    monkeypatch.setattr(scanner_runner, "fetch_dex_pairs", lambda a, c=None: dex)
    monkeypatch.setattr(scanner_runner, "fetch_rugcheck", lambda m: rug)
    monkeypatch.setattr(scanner_runner, "fetch_honeypot", lambda a, cid: hp)
    return memecheck.run_token(addr, forced_chain=chain, as_json=True, **kwargs)


def dead(message: str = "HTTP 503 for https://api.dexscreener.com/x"):
    return (None, [], message)


def found(*pairs_):
    return (pairs_[0], list(pairs_), None)


# ----------------------------- the verdict table --------------------------


def test_clean_needs_every_check_to_have_run() -> None:
    assert make_verdict([], None).startswith(CLEAN)
    assert make_verdict([], {"is_honeypot": False}, [], market_data=True).startswith(CLEAN)
    incomplete = make_verdict([], None, ["holder concentration"])
    assert incomplete.startswith("INCOMPLETE") and "1 check did not run" in incomplete
    assert "3 checks did not run" in make_verdict([], None, ["a", "b", "c"])
    assert make_verdict([], None, ["market data"], market_data=False).startswith("NO DATA")
    assert CLEAN not in incomplete


def test_flags_and_honeypot_outrank_missing_checks() -> None:
    one, many = ["x"], ["x"] * HARD_PASS_FLAG_COUNT
    assert make_verdict(one, None, ["a"], market_data=False).startswith("RISKY")
    assert make_verdict(many, None, ["a"]) == "HARD PASS"
    assert make_verdict(many[:-1], None).startswith("RISKY")   # one short of the count
    assert make_verdict([], {"is_honeypot": True}, ["a"], market_data=False).startswith("HONEYPOT")
    assert make_verdict(many, {"is_honeypot": True}).startswith("HONEYPOT")


@pytest.mark.parametrize("verdict, code", [
    (make_verdict([], None), EXIT_CLEAN),
    (make_verdict(["x"], None), EXIT_FLAGS),
    (make_verdict(["x"] * HARD_PASS_FLAG_COUNT, None), EXIT_FLAGS),
    (make_verdict([], {"is_honeypot": True}), EXIT_HONEYPOT),
    (make_verdict([], None, ["a"]), EXIT_INCOMPLETE),
    (make_verdict([], None, ["a"], market_data=False), EXIT_INCOMPLETE),
])
def test_exit_codes(verdict: str, code: int) -> None:
    assert exit_code_for(verdict, []) == code
    assert (EXIT_CLEAN, EXIT_FLAGS, EXIT_HONEYPOT, EXIT_INCOMPLETE) == (0, 1, 2, 3)
    assert is_incomplete(verdict) is (code == EXIT_INCOMPLETE)


# ----------------------------- whole scans ---------------------------------


def test_every_source_dead_is_no_data_not_a_pass(monkeypatch) -> None:
    for addr, kind in ((EVM, "honeypot"), (SOL, "rugcheck")):
        result, code = scan(monkeypatch, addr, dead(), rug={"_error": "HTTP 500"}, hp={"_error": "timeout"})
        assert code == 3
        assert result["verdict"].startswith("NO DATA") and CLEAN not in result["verdict"]
        assert result["flags"] == [] and result["complete"] is False
        assert any("market data" in item and "HTTP 503" in item for item in result["not_checked"])
        assert result["sources"][kind]["metrics"]["available"] is False
        assert len(result["not_checked"]) == 2   # the market data and the contract check


def test_an_address_that_is_no_token_is_no_data(monkeypatch) -> None:
    result, code = scan(monkeypatch, "hello-not-an-address", dead("No DEX pairs found"), hp=honeypot_ok())
    assert code == 3 and result["verdict"].startswith("NO DATA")
    assert result["chain"] is None


ASSUMED = " [honeypot.is was asked about this address on Ethereum]"


def test_with_no_known_chain_the_contract_is_asked_about_on_ethereum_and_only_a_flag_counts(monkeypatch) -> None:
    """0.7.2 asked about chain 1 whenever it did not know the chain, without saying so.
    A honeypot it found that way is still found. What changed: a pass on Ethereum no
    longer clears anything, and the scan says which chain it asked about."""
    asked = []
    trap = honeypot_ok(honeypotResult={"isHoneypot": True, "honeypotReason": "cannot sell"})
    monkeypatch.setattr(scanner_runner, "fetch_dex_pairs", lambda a, c=None: dead("No DEX pairs found"))
    monkeypatch.setattr(scanner_runner, "fetch_honeypot", lambda a, cid: asked.append(cid) or trap)
    result, code = memecheck.run_token(EVM, as_json=True)
    assert asked == [1] and (result["verdict"], code) == ("HONEYPOT — do not buy", 2)
    assert result["flags"] == ["HONEYPOT: you can buy but not sell — cannot sell." + ASSUMED]
    block = result["sources"]["honeypot"]
    assert (block["chain_id"], block["chain_assumed"], block["metrics"]["asked_about"]) == (1, True, "ethereum")
    assert block["notes"][0] == ("Asked about this address on Ethereum: the chain is unknown: no pool with a "
                                 "readable chain was found and no --chain was given.")
    # a pass on Ethereum: nothing is cleared
    monkeypatch.setattr(scanner_runner, "fetch_honeypot", lambda a, cid: asked.append(cid) or honeypot_ok())
    result, code = memecheck.run_token(EVM, as_json=True)
    assert code == 3 and result["verdict"].startswith("NO DATA") and result["flags"] == []
    assert "chain is unknown" in result["not_checked"][-1] and "on the token's own chain" in result["not_checked"][-1]
    # other flags from that answer count too, as they did
    taxed = honeypot_ok(simulationResult={"buyTax": 0, "sellTax": 60})
    monkeypatch.setattr(scanner_runner, "fetch_honeypot", lambda a, cid: taxed)
    result, code = memecheck.run_token(EVM, as_json=True)
    assert result["flags"] == ["Sell tax 60.0% — the contract skims you on exit." + ASSUMED] and code == 1
    assert result["market_data"] is False            # which is what makes `prep` refuse
    # with a chain given, the same dead market lets the contract be asked about on that chain
    asked.clear()
    monkeypatch.setattr(scanner_runner, "fetch_honeypot", lambda a, cid: asked.append(cid) or honeypot_ok())
    result, code = memecheck.run_token(EVM, forced_chain="bsc", as_json=True)
    assert asked == [56] and result["chain"] == "bsc" and result["sources"]["honeypot"]["chain_assumed"] is False
    assert code == 3 and result["verdict"].startswith("NO DATA")


def test_a_chain_this_tool_has_no_id_for_is_asked_about_on_ethereum_too(monkeypatch, capsys) -> None:
    """PulseChain is a fork of Ethereum: the same contracts sit at the same addresses.
    0.7.2 asked about Ethereum for any chain it had no id for."""
    asked = []
    trap = honeypot_ok(honeypotResult={"isHoneypot": True, "honeypotReason": "cannot sell"})
    monkeypatch.setattr(scanner_runner, "fetch_dex_pairs", lambda a, c=None: found(pair(chain="pulsechain")))
    monkeypatch.setattr(scanner_runner, "fetch_honeypot", lambda a, cid: asked.append(cid) or trap)
    result, code = memecheck.run_token(EVM, as_json=True)
    assert asked == [1] and result["chain"] == "pulsechain"
    assert (result["verdict"], code) == ("HONEYPOT — do not buy", 2)
    monkeypatch.setattr(scanner_runner, "fetch_honeypot", lambda a, cid: asked.append(cid) or honeypot_ok())
    result, code = memecheck.run_token(EVM, as_json=True)
    assert code == 3 and result["verdict"].startswith("INCOMPLETE") and result["flags"] == []
    assert result["not_checked"] == ["contract (honeypot, sell tax, source) on the token's own chain — "
                                     "no contract check exists here for chain 'pulsechain'"]
    capsys.readouterr()
    memecheck.run_token(EVM, as_json=False)
    out = capsys.readouterr().out
    assert "--- Contract (honeypot.is / Ethereum, asked in place of pulsechain) ---" in out
    assert "A flag here counts. A pass here does not clear the token on its own chain." in out


def test_market_fine_and_contract_source_dead_is_incomplete(monkeypatch) -> None:
    result, code = scan(monkeypatch, SOL, found(pair()), rug={"_error": "HTTP 500"})
    assert code == 3 and result["verdict"].startswith("INCOMPLETE")
    assert result["flags"] == [] and len(result["not_checked"]) == 1
    assert "RugCheck did not answer" in result["not_checked"][0]
    result, code = scan(monkeypatch, EVM, found(pair(chain="ethereum")), hp={"_error": "HTTP 503 for x"})
    assert code == 3 and "honeypot.is" in result["not_checked"][0]


def test_everything_answered_and_nothing_flagged_is_the_only_clean_result(monkeypatch) -> None:
    result, code = scan(monkeypatch, SOL, found(pair()), rug=rug_report())
    assert (code, result["flags"], result["not_checked"], result["complete"]) == (0, [], [], True)
    assert result["verdict"].startswith(CLEAN) and result["chain"] == "solana"
    result, code = scan(monkeypatch, EVM, found(pair(chain="base")), hp=honeypot_ok())
    assert (code, result["not_checked"], result["complete"]) == (0, [], True)
    assert result["sources"]["honeypot"]["chain_id"] == 8453


def test_flags_stay_flags_when_checks_are_missing_too(monkeypatch, capsys) -> None:
    thin = pair(usd=THIN_LIQ_USD - 1)
    result, code = scan(monkeypatch, SOL, found(thin), rug={"_error": "HTTP 500"})
    assert code == 1 and result["verdict"].startswith("RISKY")
    assert result["not_checked"] and result["complete"] is False
    monkeypatch.setattr(scanner_runner, "fetch_dex_pairs", lambda a, c=None: found(thin))
    memecheck.run_token(SOL)
    printed = capsys.readouterr().out
    assert "NOT CHECKED" in printed and "[?] contract and holders" in printed
    assert "1 check did not run; the flags above are a minimum" in printed


def test_a_honeypot_is_a_honeypot_whatever_else_is_missing(monkeypatch) -> None:
    trap = honeypot_ok(honeypotResult={"isHoneypot": True, "honeypotReason": "cannot sell"},
                       simulationResult={}, contractCode={})
    result, code = scan(monkeypatch, EVM, dead(), hp=trap, chain="ethereum")
    assert code == 2 and result["verdict"].startswith("HONEYPOT")


def test_the_printed_scan_lists_what_was_not_checked(monkeypatch, capsys) -> None:
    monkeypatch.setattr(scanner_runner, "fetch_dex_pairs", lambda a, c=None: dead())
    monkeypatch.setattr(scanner_runner, "fetch_rugcheck", lambda m: {"_error": "HTTP 500"})
    _result, code = memecheck.run_token(SOL)
    printed = capsys.readouterr().out
    assert code == 3
    assert "Verdict: NO DATA" in printed and CLEAN not in printed
    assert printed.count("[?]") == 2 and "did not run; the flags above" not in printed


def test_a_buy_that_cannot_be_simulated_is_listed(monkeypatch) -> None:
    no_reserves = pair(liquidity={"usd": None}, priceNative=None)
    result, code = scan(monkeypatch, SOL, found(no_reserves), rug=rug_report(), buy_size_usd=250.0)
    assert result["sources"]["exit_simulator"]["metrics"]["supported"] is False
    assert result["not_checked"] == [
        "liquidity size (no pool reports a figure)",
        "price impact of a $250.00 buy (the pool's reserves gave no figure)",
    ]
    assert code == 3
    # with reserves the simulation runs and nothing is left open
    result, code = scan(monkeypatch, SOL, found(pair()), rug=rug_report(), buy_size_usd=250.0)
    assert result["sources"]["exit_simulator"]["metrics"]["supported"] is True
    assert result["not_checked"] == []


# ----------------------------- market data ---------------------------------


def test_zero_liquidity_is_the_thinnest_liquidity_not_an_unknown() -> None:
    drained = pair(liquidity={"usd": 0, "base": 0, "quote": 0})
    flags, notes, metrics = analyze_dexscreener(drained, [drained])
    assert metrics["liquidity_usd"] == 0.0
    assert any(f.startswith("Thin liquidity ($0.00)") for f in flags)
    assert not any("liquidity size" in item for item in metrics["not_checked"])


def test_liquidity_no_pool_reports_is_not_checked_and_raises_no_flag() -> None:
    curve = {k: v for k, v in pair(dex="pumpfun").items() if k != "liquidity"}
    flags, notes, metrics = analyze_dexscreener(curve, [curve])
    assert metrics["liquidity_usd"] is None and metrics["pools_reporting_liquidity"] == 0
    assert flags == []
    assert metrics["not_checked"] == ["liquidity size (no pool reports a figure)"]
    assert any("was not checked" in n for n in notes)


def test_pools_without_a_figure_are_counted_out_of_the_total() -> None:
    curve = {k: v for k, v in pair(dex="pumpfun").items() if k != "liquidity"}
    deep = pair(usd=40_000.0)
    flags, notes, metrics = analyze_dexscreener(deep, [deep, curve])
    assert metrics["liquidity_usd"] == 40_000.0 and metrics["pools_reporting_liquidity"] == 1
    assert "1 of 2 pools report no liquidity figure; the total covers the rest." in notes
    assert metrics["not_checked"] == []


def test_zero_volume_is_dead_and_missing_volume_is_unknown() -> None:
    quiet = pair(volume={"h24": 0})
    flags, _notes, metrics = analyze_dexscreener(quiet, [quiet])
    assert metrics["volume_24h_usd"] == 0.0 and metrics["vol_liq_ratio"] == 0.0
    assert any("interest looks dead" in f for f in flags)
    silent = pair(volume={})
    flags, _notes, metrics = analyze_dexscreener(silent, [silent])
    assert metrics["volume_24h_usd"] is None and flags == []
    assert metrics["not_checked"] == ["trading volume against liquidity (no volume reported)"]


def test_other_missing_market_fields_are_listed() -> None:
    bare = {k: v for k, v in pair().items() if k not in ("marketCap", "pairCreatedAt", "txns")}
    flags, _notes, metrics = analyze_dexscreener(bare, [bare])
    assert flags == []
    assert metrics["not_checked"] == [
        "age (no pool creation time reported)",
        "liquidity against market cap (no market cap reported)",
        "buy/sell balance (no transaction counts reported)",
    ]
    # a pool that reports its counts as zero has had no trades: nothing is unknown
    idle = pair(txns={"h24": {"buys": 0, "sells": 0}})
    assert analyze_dexscreener(idle, [idle])[2]["not_checked"] == []


def test_numbers_sent_as_strings_or_junk() -> None:
    odd = pair(liquidity={"usd": "12000.5"}, volume={"h24": "nan"})
    flags, _notes, metrics = analyze_dexscreener(odd, [odd])
    assert metrics["liquidity_usd"] == 12000.5 and metrics["volume_24h_usd"] is None
    assert any(f.startswith("Thin liquidity") for f in flags)


# ----------------------------- RugCheck ------------------------------------


def test_the_summary_says_nothing_about_authorities_or_holders() -> None:
    flags, notes, metrics = analyze_rugcheck(rug_summary())
    text = "\n".join(notes)
    assert "revoked" not in text          # up to 0.7.2: "Mint authority: revoked" from an absent field
    assert metrics["authorities_reported"] is False
    assert metrics["mint_authority"] is None and metrics["top10_pct"] is None
    assert metrics["not_checked"] == [
        "mint and freeze authority (RugCheck sent its summary only)",
        "holder concentration (no holder list in RugCheck's answer)",
    ]
    assert flags == [] and metrics["lp_locked_pct"] == 90.4 and metrics["lp_pools_counted"] == 0


def test_the_summarys_lp_figure_is_read_and_can_flag() -> None:
    low = LP_LOCKED_FLOOR_PCT - 19.2
    flags, _notes, metrics = analyze_rugcheck(rug_summary(lpLockedPct=low))
    assert metrics["lp_locked_pct"] == low
    assert flags == [f"Only {low:.1f}% of LP locked — the rest can be pulled."]


def test_authorities_are_read_from_either_place_the_full_report_has_them() -> None:
    held = "SomeAuthority1111111111111111111111111111111"
    top_level_only = rug_report(mintAuthority=held, freezeAuthority=None)
    del top_level_only["token"]
    flags, notes, metrics = analyze_rugcheck(top_level_only)
    assert metrics["authorities_reported"] is True and metrics["mint_authority"] == held
    assert any("Mint authority NOT revoked" in f for f in flags)
    assert "Freeze authority: revoked" in notes
    block_only = rug_report(token={"mintAuthority": None, "freezeAuthority": held})
    del block_only["mintAuthority"], block_only["freezeAuthority"]
    flags, notes, _metrics = analyze_rugcheck(block_only)
    assert any("Freeze authority active" in f for f in flags) and "Mint authority: revoked" in notes


def test_lp_locked_is_the_share_of_all_pooled_liquidity() -> None:
    # Shaped like BONK on 2026-12-28: the deepest pool fully locked, the token 38% locked.
    markets = [
        {"lp": {"lpLockedPct": 100, "lpLockedUSD": 873_530.0, "baseUSD": 400_000.0, "quoteUSD": 473_530.0}},
        {"lp": {"lpLockedPct": 0, "lpLockedUSD": 0, "baseUSD": 300_000.0, "quoteUSD": 231_810.0}},
        {"lp": {"lpLockedPct": 0, "lpLockedUSD": 0, "baseUSD": 500_000.0, "quoteUSD": 396_660.0}},
    ]
    pooled = sum(m["lp"]["baseUSD"] + m["lp"]["quoteUSD"] for m in markets)
    expected = 100 * 873_530.0 / pooled
    value, pools = lp_locked_pct({"markets": markets})
    assert value == pytest.approx(expected) and pools == 3
    assert markets[0]["lp"]["lpLockedPct"] == 100 and expected < LP_LOCKED_FLOOR_PCT
    flags, notes, metrics = analyze_rugcheck(rug_report(markets=markets))
    assert metrics["lp_locked_pct"] == pytest.approx(expected)
    assert metrics["lp_locked_deepest_pool_pct"] == 100
    assert f"LP locked/burned: {expected:.1f}% of pooled liquidity, 3 pools; deepest pool 100.0%" in notes
    assert flags == [f"Only {expected:.1f}% of LP locked — the rest can be pulled."]


def test_an_unlocked_deepest_pool_is_flagged_as_it_always_was() -> None:
    # The other way round: the largest pool (40% of the liquidity) is unlocked, the rest
    # is locked. 60% of the pooled liquidity is locked, which alone would pass the 50%
    # floor. 0.7.2 read the largest pool and flagged this token; it is still flagged.
    markets = [
        {"lp": {"lpLockedPct": 0, "lpLockedUSD": 0, "baseUSD": 200_000.0, "quoteUSD": 200_000.0}},
        {"lp": {"lpLockedPct": 100, "lpLockedUSD": 350_000.0, "baseUSD": 175_000.0, "quoteUSD": 175_000.0}},
        {"lp": {"lpLockedPct": 100, "lpLockedUSD": 250_000.0, "baseUSD": 125_000.0, "quoteUSD": 125_000.0}},
    ]
    assert lp_locked_pct({"markets": markets}) == (pytest.approx(60.0), 3)
    assert deepest_pool_locked_pct({"markets": markets}) == 0
    assert 60.0 >= LP_LOCKED_FLOOR_PCT
    flags, notes, metrics = analyze_rugcheck(rug_report(markets=markets))
    assert flags == ["Only 0.0% of the deepest pool's LP is locked — it can be pulled "
                     "(60.0% of all pooled liquidity is locked)."]
    assert "LP locked/burned: 60.0% of pooled liquidity, 3 pools; deepest pool 0.0%" in notes
    # both readings at or above the floor: no flag, and never two flags for the one fact
    for m in markets:
        m["lp"]["lpLockedPct"], m["lp"]["lpLockedUSD"] = 100, m["lp"]["baseUSD"] + m["lp"]["quoteUSD"]
    assert analyze_rugcheck(rug_report(markets=markets))[0] == []
    for m in markets:
        m["lp"]["lpLockedPct"], m["lp"]["lpLockedUSD"] = 0, 0
    assert len(analyze_rugcheck(rug_report(markets=markets))[0]) == 1


def test_a_single_pool_whose_two_figures_agree_is_printed_once() -> None:
    flags, notes, metrics = analyze_rugcheck(rug_report())
    assert metrics["lp_pools_counted"] == 1 and metrics["lp_locked_deepest_pool_pct"] == 99.7
    assert "LP locked/burned: 99.7%" in notes and flags == []


def test_the_first_pools_own_figure_is_always_consulted() -> None:
    """0.7.2 read the first pool's stated percentage and nothing else. Whatever the
    dollar figures say, a token it flagged on that percentage is still flagged."""
    # one pool: its stated share is 10%, its dollar figures say everything is locked
    odd = {"markets": [{"lp": {"lpLockedPct": 10, "lpLockedUSD": 100.0, "baseUSD": 50.0, "quoteUSD": 50.0}}]}
    assert lp_locked_pct(odd) == (100.0, 1) and deepest_pool_locked_pct(odd) == 10
    flags, notes, metrics = analyze_rugcheck(rug_report(**odd))
    assert flags == ["Only 10.0% of the deepest pool's LP is locked — it can be pulled "
                     "(100.0% of all pooled liquidity is locked)."]
    assert "LP locked/burned: 100.0%; deepest pool 10.0%" in notes
    # two pools: the first states 10% and gives no dollar figures, the second is fully locked
    mixed = {"markets": [{"lp": {"lpLockedPct": 10}},
                         {"lp": {"lpLockedPct": 100, "lpLockedUSD": 100.0, "baseUSD": 50.0, "quoteUSD": 50.0}}]}
    flags, notes, metrics = analyze_rugcheck(rug_report(**mixed))
    assert metrics["lp_pools_counted"] == 1 and metrics["lp_locked_deepest_pool_pct"] == 10
    assert len(flags) == 1 and flags[0].startswith("Only 10.0% of the deepest pool's LP is locked")
    assert "1 of 2 pools give no dollar figures and are left out of that share." in notes


def test_the_lp_floor_is_fifty_percent_exactly() -> None:
    def one_pool(pct_locked: float) -> dict:
        return {"markets": [{"lp": {"lpLockedPct": pct_locked}}]}

    assert LP_LOCKED_FLOOR_PCT == 50.0
    assert analyze_rugcheck(rug_report(**one_pool(50.0)))[0] == []                  # at the floor: not under it
    assert len(analyze_rugcheck(rug_report(**one_pool(49.99)))[0]) == 1


def test_lp_locked_fallbacks() -> None:
    # no dollar figures: the first pool's own percentage, as before
    assert lp_locked_pct({"markets": [{"lp": {"lpLockedPct": 20.0}}, {"lp": {"lpLockedPct": 90.0}}]}) == (20.0, 1)
    # pools listed with dollars that add up to nothing: fall through to the percentage
    empty = {"markets": [{"lp": {"lpLockedPct": 55.0, "baseUSD": 0, "quoteUSD": 0, "lpLockedUSD": 0}}]}
    assert lp_locked_pct(empty) == (55.0, 1)
    assert lp_locked_pct({"lpLockedPct": 30.79}) == (30.79, 0)       # the summary
    assert lp_locked_pct({"markets": []}) == (None, 0)
    assert lp_locked_pct({"markets": None}) == (None, 0)
    # a single pool reads the same either way
    one = {"markets": [{"lp": {"lpLockedPct": 99.7, "lpLockedUSD": 99.7, "baseUSD": 60.0, "quoteUSD": 40.0}}]}
    assert lp_locked_pct(one) == (pytest.approx(99.7), 1)


def test_no_pool_and_no_holders_are_not_checked() -> None:
    flags, notes, metrics = analyze_rugcheck(rug_report(markets=[], topHolders=[]))
    assert flags == []
    assert metrics["not_checked"] == [
        "LP lock (RugCheck lists no pool for it)",
        "holder concentration (no holder list in RugCheck's answer)",
    ]


@pytest.mark.parametrize("risk_name, own_fact", [
    ("Mint Authority still enabled", {"mintAuthority": "Auth", "token": {"mintAuthority": "Auth", "freezeAuthority": None}}),
    ("Freeze Authority still enabled", {"token": {"mintAuthority": None, "freezeAuthority": "Auth"}}),
    ("Large Amount of LP Unlocked", {"markets": [{"lp": {"lpLockedPct": 5.0}}]}),
    ("Top 10 holders high ownership", {"topHolders": [{"pct": 9.0} for _ in range(10)]}),
    ("High holder concentration", {"topHolders": [{"pct": 9.0} for _ in range(10)]}),
])
def test_a_risk_that_restates_a_check_is_still_a_flag_of_its_own(risk_name: str, own_fact: dict) -> None:
    """The verdict counts flags and HARD PASS was set at four with RugCheck's risks counted
    next to the scan's own checks. Counting a restated fact once would lower the count,
    and with it some verdicts, so it stays as it was (names as RugCheck sent them on 2026-12-28)."""
    risk = {"name": risk_name, "level": "danger", "description": "as RugCheck words it"}
    alone, _notes, _m = analyze_rugcheck(rug_report(**own_fact))
    assert len(alone) == 1                       # the scan's own flag for the fact
    with_risk, notes, _m = analyze_rugcheck(rug_report(risks=[risk], **own_fact))
    assert with_risk == alone + [f"RugCheck risk: {risk_name} — as RugCheck words it"]
    assert not any("counted once" in n for n in notes)


def test_a_new_token_of_a_creator_with_a_history_stays_a_hard_pass(monkeypatch) -> None:
    # Shaped like a pump.fun launch scanned live on 2026-12-28: no pool listed yet, one
    # wallet holding everything, and RugCheck's own three risks.
    report = rug_report(
        topHolders=[{"pct": 100.0, "insider": False}],
        risks=[
            {"name": "High holder concentration", "level": "warn", "description": "top 10 hold more than 50%"},
            {"name": "Creator history of rugged tokens", "level": "danger", "description": "creator has rugged"},
            {"name": "Single holder ownership", "level": "danger", "description": "one user holds a lot"},
        ],
    )
    result, code = scan(monkeypatch, SOL, dead("No DEX pairs found"), rug=report)
    assert len(result["flags"]) == 4 == HARD_PASS_FLAG_COUNT
    assert (result["verdict"], code) == ("HARD PASS", 1)
    assert result["not_checked"] and result["complete"] is False


def test_risks_about_other_facts_always_count() -> None:
    risks = [
        {"name": "Single holder ownership", "level": "danger", "description": "one wallet"},
        {"name": "Creator history of rugged tokens", "level": "danger", "description": "creator"},
        {"name": "Mutable metadata", "level": "warn", "description": "can change"},
        {"name": "Something informational", "level": "info", "description": "ignored"},
    ]
    held = {"mintAuthority": "Auth", "token": {"mintAuthority": "Auth", "freezeAuthority": None}}
    flags, _notes, _m = analyze_rugcheck(rug_report(risks=risks, **held))
    assert len(flags) == 4 and sum(f.startswith("RugCheck risk:") for f in flags) == 3


# ----------------------------- honeypot.is ---------------------------------


def test_an_unsupported_chain_is_named_as_such() -> None:
    answer = {"_error": "HTTP 400 for https://api.honeypot.is/v2/IsHoneypot?address=0x9&chainID=42161: Invalid chain"}
    flags, notes, metrics = analyze_honeypot(answer)
    assert flags == [] and metrics["available"] is False
    assert "does not cover this chain" in metrics["error_reason"]
    assert "does not cover this chain" in metrics["not_checked"][0]
    # the same status without the server's words still reads as before
    plain = analyze_honeypot({"_error": "HTTP 400 for https://api.honeypot.is/v2/IsHoneypot?address=0x9&chainID=1"})
    assert plain[2]["error_reason"] == "no liquidity pair found, or token not indexed yet"


def _without(answer: dict, key: str) -> dict:
    return {k: v for k, v in answer.items() if k != key}


@pytest.mark.parametrize("answer", [
    honeypot_ok(honeypotResult={}),                          # no verdict at all
    honeypot_ok(honeypotResult={"isHoneypot": None}),        # a null verdict
    honeypot_ok(honeypotResult={"isHoneypot": 0}),           # falsy, and not the word false
    honeypot_ok(honeypotResult={"isHoneypot": ""}),
    honeypot_ok(honeypotResult={"isHoneypot": []}),
    honeypot_ok(honeypotResult="unknown"),
    honeypot_ok(simulationSuccess=False),                    # the simulation behind it failed
    honeypot_ok(simulationSuccess=None),
    honeypot_ok(simulationSuccess="false"),
    honeypot_ok(simulationSuccess=0),
    _without(honeypot_ok(), "simulationSuccess"),            # or was not reported
])
def test_no_verdict_is_not_can_sell(answer: dict) -> None:
    flags, notes, metrics = analyze_honeypot(answer)
    assert "Honeypot check: can sell" not in notes       # up to 0.7.2 it was printed
    assert metrics["is_honeypot"] is None and flags == []
    assert metrics["not_checked"] == ["honeypot (honeypot.is could not simulate a sell)"]


def test_can_sell_needs_an_explicit_no_from_a_simulation_that_succeeded() -> None:
    flags, notes, metrics = analyze_honeypot(honeypot_ok())
    assert "Honeypot check: can sell" in notes and metrics["not_checked"] == [] and flags == []
    assert metrics["is_honeypot"] is False and metrics["open_source"] is True


@pytest.mark.parametrize("open_source", [None, 0, "false", "yes", 1])
def test_source_published_needs_an_explicit_yes(open_source) -> None:
    flags, _notes, metrics = analyze_honeypot(honeypot_ok(contractCode={"openSource": open_source}))
    assert flags == [] and metrics["open_source"] is None
    assert metrics["not_checked"] == ["whether the contract source is published (not in honeypot.is's answer)"]
    closed = analyze_honeypot(honeypot_ok(contractCode={"openSource": False}))
    assert closed[0] == ["Contract not fully open source — unverifiable behaviour."]


def test_taxes_sent_as_text_are_still_read() -> None:
    flags, notes, metrics = analyze_honeypot(honeypot_ok(simulationResult={"buyTax": "1", "sellTax": "12.5"}))
    assert metrics["sell_tax_pct"] == 12.5 and "Buy tax: 1.0%   Sell tax: 12.5%" in notes
    assert flags == ["Sell tax 12.5% — the contract skims you on exit."]
    junk = analyze_honeypot(honeypot_ok(simulationResult={"sellTax": "a lot"}))
    assert junk[0] == [] and junk[2]["not_checked"] == ["sell tax (not in honeypot.is's answer)"]


def test_missing_tax_and_source_fields_are_listed() -> None:
    _flags, _notes, metrics = analyze_honeypot(honeypot_ok(simulationResult={}, contractCode={}))
    assert metrics["not_checked"] == [
        "sell tax (not in honeypot.is's answer)",
        "whether the contract source is published (not in honeypot.is's answer)",
    ]
    assert analyze_honeypot("not a dict")[2]["available"] is False      # type: ignore[arg-type]
    assert honeypot_not_run("why")[2]["not_checked"] == ["contract (honeypot, sell tax, source) — why"]


# ----------------------------- chains --------------------------------------


@pytest.mark.parametrize("typed, meant", [
    ("eth", "ethereum"), ("ETH", "ethereum"), (" Arb ", "arbitrum"), ("matic", "polygon"),
    ("op", "optimism"), ("avax", "avalanche"), ("bnb", "bsc"), ("binance", "bsc"), ("sol", "solana"),
    ("base", "base"), ("Ethereum", "ethereum"), ("linea", "linea"), ("", None), (None, None), ("  ", None),
])
def test_chain_names(typed, meant) -> None:
    assert normalise_chain(typed) == meant


def _two_chain_answer() -> dict:
    return {"pairs": [
        pair(chain="ethereum", usd=25_000_000.0),
        pair(chain="pulsechain", usd=9_000_000.0),
        pair(chain="ethereum", usd=400_000.0),
    ]}


def test_a_short_chain_name_selects_that_chains_pools(monkeypatch) -> None:
    monkeypatch.setattr(sources_mod, "get_json", lambda url, timeout=15: _two_chain_answer())
    for name in ("eth", "ethereum", "ETH"):
        primary, pairs, err = fetch_dexscreener(EVM, name)
        assert err is None and [p["chainId"] for p in pairs] == ["ethereum", "ethereum"]
        assert primary["liquidity"]["usd"] == 25_000_000.0
    primary, pairs, err = fetch_dexscreener(EVM, "pulsechain")
    assert [p["liquidity"]["usd"] for p in pairs] == [9_000_000.0]
    # no chain given: the chain of the deepest pool, and only that chain
    primary, pairs, err = fetch_dexscreener(EVM)
    assert [p["chainId"] for p in pairs] == ["ethereum", "ethereum"]


def test_a_chain_with_no_pools_is_an_error_not_every_chain_added_up(monkeypatch) -> None:
    # Up to 0.7.2 `--chain base` on this answer returned all three pools as "base".
    monkeypatch.setattr(sources_mod, "get_json", lambda url, timeout=15: _two_chain_answer())
    primary, pairs, err = fetch_dexscreener(EVM, "base")
    assert primary is None and pairs == []
    assert err == "No pools for this token on chain 'base'. DexScreener lists it on: ethereum, pulsechain."


def test_every_source_is_asked_about_the_same_chain_and_all_errors_are_kept(monkeypatch) -> None:
    asked = []

    def first(addr, chain):
        asked.append(("dexscreener", chain))
        return None, [], "nothing on that chain"

    def second(addr, chain):
        asked.append(("geckoterminal", chain))
        return None, [], "HTTP 404"

    monkeypatch.setattr(sources_mod, "_try_dexscreener", first)
    monkeypatch.setattr(sources_mod, "_try_geckoterminal", second)
    primary, pairs, err = fetch_dex_pairs(EVM, "ARB")
    assert asked == [("dexscreener", "arbitrum"), ("geckoterminal", "arbitrum")]
    assert err == "dexscreener: nothing on that chain | geckoterminal: HTTP 404"
    monkeypatch.setattr(sources_mod, "_try_geckoterminal", lambda a, c: (pair(chain=c), [pair(chain=c)], None))
    primary, pairs, err = fetch_dex_pairs(EVM, "ARB")
    assert err is None and primary["chainId"] == "arbitrum" and primary["_source"] == "geckoterminal"


def test_answers_that_are_not_objects_do_not_crash_the_fetchers(monkeypatch) -> None:
    for junk in ([], [1, 2], "text", 7):
        monkeypatch.setattr(sources_mod, "get_json", lambda url, timeout=15, junk=junk: junk)
        primary, pairs, err = fetch_dexscreener(EVM)
        assert primary is None and "not a JSON object" in err
        assert "_error" in sources_mod.fetch_rugcheck(SOL)
        assert "_error" in sources_mod.fetch_honeypot(EVM, 1)
    monkeypatch.setattr(sources_mod, "get_json", lambda url, timeout=15: {"pairs": None})
    assert fetch_dexscreener(EVM)[2].startswith("No DEX pairs found")


def test_rugcheck_falls_back_to_its_summary(monkeypatch) -> None:
    urls = []

    def fake(url, timeout=15):
        urls.append(url)
        return {"_error": "HTTP 500"} if url.endswith("/report") else rug_summary()

    monkeypatch.setattr(sources_mod, "get_json", fake)
    assert sources_mod.fetch_rugcheck(SOL) == rug_summary()
    assert [u.rsplit("/", 1)[1] for u in urls] == ["report", "summary"]


# ----------------------------- the HTTP helper ------------------------------


class _Answer:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


def _http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x.test/y", code, "Bad", None, io.BytesIO(body))  # type: ignore[arg-type]


def test_the_servers_own_words_survive_an_error_status(monkeypatch) -> None:
    def refuse(req, timeout=15):
        raise _http_error(400, b'{"code":400,"error":"Invalid chain"}')

    monkeypatch.setattr(http_mod.urllib.request, "urlopen", refuse)
    assert http_mod.get_json("https://x.test/y") == {"_error": "HTTP 400 for https://x.test/y: Invalid chain"}


@pytest.mark.parametrize("body", [b"", b"<html>bad gateway</html>", b"[1,2]", b'{"detail": 5}', b'{"error": null}'])
def test_an_error_status_without_usable_words_reads_as_before(monkeypatch, body: bytes) -> None:
    def refuse(req, timeout=15):
        raise _http_error(502, body)

    monkeypatch.setattr(http_mod.urllib.request, "urlopen", refuse)
    assert http_mod.get_json("https://x.test/y") == {"_error": "HTTP 502 for https://x.test/y"}


def test_bodies_that_are_not_objects(monkeypatch) -> None:
    def answer(body):
        return lambda req, timeout=15: _Answer(body)

    monkeypatch.setattr(http_mod.urllib.request, "urlopen", answer(b"null"))
    assert http_mod.get_json("https://x.test/y") == {"_error": "empty answer (null) from https://x.test/y"}
    monkeypatch.setattr(http_mod.urllib.request, "urlopen", answer(b'[{"symbol": "XBTUSD"}]'))
    assert http_mod.get_json("https://x.test/y") == [{"symbol": "XBTUSD"}]      # BitMEX answers with a list
    monkeypatch.setattr(http_mod.urllib.request, "urlopen", answer(json.dumps({"pairs": []}).encode()))
    assert http_mod.get_json("https://x.test/y") == {"pairs": []}
    monkeypatch.setattr(http_mod.urllib.request, "urlopen", answer(b"not json"))
    assert http_mod.get_json("https://x.test/y")["_error"].startswith("JSONDecodeError")
    assert http_mod.as_object({"a": 1}, "X") == {"a": 1}
    assert http_mod.as_object([1], "X") == {"_error": "unexpected answer from X (not a JSON object)"}


# ----------------------------- answers in shapes nobody planned for ---------


def test_number_and_obj() -> None:
    assert [number(x) for x in (5, 5.5, "12.5", " 3 ")] == [5.0, 5.5, 12.5, 3.0]
    for junk in (None, True, False, "abc", "", [], {}, float("nan"), float("inf"), "nan", "inf",
                 10 ** 400, -(10 ** 400), "1e999"):
        assert number(junk) is None, junk
    assert obj({"a": 1}) == {"a": 1}
    assert [obj(x) for x in (None, 5, "x", [1], True)] == [{}] * 5


def test_figures_sent_as_text_are_read_as_figures() -> None:
    odd = pair(marketCap="5000000", txns={"h24": {"buys": "5", "sells": "40"}},
               liquidity={"usd": "8000"}, volume={"h24": "4000"})
    flags, notes, metrics = analyze_dexscreener(odd, [odd])
    assert (metrics["market_cap_usd"], metrics["buys_24h"], metrics["sells_24h"]) == (5_000_000.0, 5, 40)
    assert metrics["liq_mc_ratio"] == pytest.approx(8000 / 5_000_000)
    assert any(f.startswith("Thin liquidity") for f in flags)
    assert "Sells heavily outpacing buys — distribution underway." in flags
    assert metrics["not_checked"] == []


@pytest.mark.parametrize("created", ["abc", float("nan"), 1e30, -5, None, [], "1e999", 10 ** 400, False])
def test_a_creation_time_that_cannot_be_read_is_an_unknown_age(created) -> None:
    odd = pair(pairCreatedAt=created)
    flags, notes, metrics = analyze_dexscreener(odd, [odd])
    assert metrics["age_hours"] is None and "Age: unknown" in notes
    assert metrics["not_checked"][0] == "age (no pool creation time reported)"
    assert len(metrics["not_checked"]) == (2 if created is False else 1)       # false is also "not a number"


def test_true_or_false_where_a_figure_belongs_is_read_as_it_was_and_said_to_be_unchecked(monkeypatch) -> None:
    """0.7.2's arithmetic read true as 1 and false as 0, and so flagged a pool whose
    liquidity came as `true` ($1: thin). Those flags are kept; and since true is not
    a figure, the scan also says the figure was not really checked."""
    note = "1 figure given as true/false instead of a number (read as 1 or 0)"
    odd = pair(liquidity={"usd": True})
    flags, notes, metrics = analyze_dexscreener(odd, [odd])
    assert "Thin liquidity ($1.00) — you ARE the slippage on the way out." in flags
    assert note in metrics["not_checked"]
    # with nothing flagged, such a scan is not called clean
    odd = pair(marketCap=None, fdv=True)
    flags, notes, metrics = analyze_dexscreener(odd, [odd])
    assert flags == [] and metrics["not_checked"] == [note]
    result, code = scan(monkeypatch, SOL, found(odd), rug=rug_report())
    assert code == 3 and result["verdict"].startswith("INCOMPLETE")
    # RugCheck: a locked share of `false` is 0%, as it was
    flags, _notes, metrics = analyze_rugcheck(rug_report(markets=[{"lp": {"lpLockedPct": False}}]))
    assert flags == ["Only 0.0% of LP locked — the rest can be pulled."] and metrics["not_checked"] == [note]
    two = "2 figures given as true/false instead of a number (read as 1 or 0)"
    flags, _notes, metrics = analyze_rugcheck(rug_report(topHolders=[{"pct": True}, {"pct": False}, {"pct": 60.0}]))
    assert metrics["top10_pct"] == 61.0 and two in metrics["not_checked"] and len(flags) == 1
    # honeypot.is: a sell tax of `true` is 1%, and listed
    flags, notes, metrics = analyze_honeypot(honeypot_ok(simulationResult={"buyTax": 0, "sellTax": True}))
    assert flags == [] and "Buy tax: 0.0%   Sell tax: 1.0%" in notes and metrics["not_checked"] == [note]


def test_a_figure_too_large_to_hold_raises_the_flag_a_huge_one_raises(monkeypatch) -> None:
    """ "1e999" parses as infinity. 0.7.2 compared it and flagged; read as "not
    reported" it would raise nothing."""
    for huge in ("1e999", float("inf"), 10 ** 400):
        washed = pair(volume={"h24": huge})
        assert any(f.startswith("Volume is") for f in analyze_dexscreener(washed, [washed])[0]), huge
        capped = pair(marketCap=huge)
        assert any(f.startswith("Liq/MC ratio 0.000 is very low") for f in analyze_dexscreener(capped, [capped])[0]), huge
        dumped = pair(txns={"h24": {"buys": 10, "sells": huge}})
        assert "Sells heavily outpacing buys — distribution underway." in analyze_dexscreener(dumped, [dumped])[0], huge
        held = rug_report(topHolders=[{"pct": huge}])
        assert any(f.startswith("Top 10 wallets hold") for f in analyze_rugcheck(held)[0]), huge
        taxed = honeypot_ok(simulationResult={"buyTax": 0, "sellTax": huge})
        assert any(f.startswith("Sell tax") for f in analyze_honeypot(taxed)[0]), huge
    for tiny in ("-1e999", float("-inf"), -(10 ** 400)):
        drained = pair(liquidity={"usd": tiny})
        assert any(f.startswith("Thin liquidity") for f in analyze_dexscreener(drained, [drained])[0]), tiny
        unlocked = rug_report(markets=[{"lp": {"lpLockedPct": tiny}}])
        assert any("of LP locked" in f for f in analyze_rugcheck(unlocked)[0]), tiny
    # and the text printed for such a figure stays short
    washed = pair(volume={"h24": "1e999"})
    _flags, notes, metrics = analyze_dexscreener(washed, [washed])
    assert all(len(line) < 200 for line in notes) and metrics["volume_24h_usd"] == HUGE


@pytest.mark.parametrize("field, junk", [
    ("liquidity", 5), ("liquidity", "deep"), ("liquidity", [1]), ("volume", 7), ("txns", "many"),
    ("txns", {"h24": 9}), ("baseToken", "TOK"), ("quoteToken", 3), ("marketCap", {"usd": 1}),
])
def test_a_block_of_the_wrong_kind_does_not_crash_the_market_checks(field: str, junk) -> None:
    odd = pair(**{field: junk})
    flags, notes, metrics = analyze_dexscreener(odd, [odd])
    assert isinstance(flags, list) and isinstance(metrics["not_checked"], list)
    assert _liq_of(odd) >= 0.0


def test_transaction_counts_that_are_not_there_are_not_zero() -> None:
    for absent in ({}, {"h24": {}}, {"h24": None}, {"h24": {"buys": None, "sells": None}}):
        odd = pair(txns=absent)
        flags, _notes, metrics = analyze_dexscreener(odd, [odd])
        assert flags == [] and metrics["not_checked"] == ["buy/sell balance (no transaction counts reported)"]
    # one of the two counts alone does not establish a balance
    for one_side in ({"h24": {"buys": 12}}, {"h24": {"buys": 12, "sells": "many"}}, {"h24": {"sells": 3, "buys": None}}):
        odd = pair(txns=one_side)
        flags, notes, metrics = analyze_dexscreener(odd, [odd])
        if "sells" in one_side["h24"] and one_side["h24"]["sells"] == 3:
            assert flags == ["Sells heavily outpacing buys — distribution underway."] and metrics["not_checked"] == []
        else:
            assert flags == [] and metrics["not_checked"] == ["buy/sell balance (1 pool gave only one of the two counts)"]
        assert "1 pool gave only one of the two counts; the other was taken as nothing." in notes
    # one pool with counts is enough for the check to run on what there is
    silent, counted = pair(txns={}), pair(txns={"h24": {"buys": 10, "sells": 40}})
    flags, _notes, metrics = analyze_dexscreener(counted, [silent, counted])
    assert metrics["not_checked"] == [] and "Sells heavily outpacing buys — distribution underway." in flags


def test_sells_with_no_buys_at_all_are_sell_pressure() -> None:
    # up to 0.7.2 a count of zero buys switched this check off
    one_way = pair(txns={"h24": {"buys": 0, "sells": 900}})
    flags, notes, _metrics = analyze_dexscreener(one_way, [one_way])
    assert flags == ["Sells heavily outpacing buys — distribution underway."]
    assert "24h txns: 0 buys / 900 sells" in notes
    balanced = pair(txns={"h24": {"buys": 600, "sells": 900}})        # exactly 1.5 times: not above it
    assert analyze_dexscreener(balanced, [balanced])[0] == []


def test_a_drained_pool_leaves_nothing_unchecked_and_one_flag() -> None:
    drained = pair(liquidity={"usd": 0, "base": 0, "quote": 0})
    flags, _notes, metrics = analyze_dexscreener(drained, [drained])
    assert metrics["not_checked"] == []                  # market cap and volume are there; nothing is unknown
    assert flags == ["Thin liquidity ($0.00) — you ARE the slippage on the way out."]


def test_the_error_of_the_lookup_is_kept_word_for_word(monkeypatch) -> None:
    result, _code = scan(monkeypatch, SOL, dead("HTTP 503 for https://api.dexscreener.com/x"), rug=rug_report())
    assert result["sources"]["dexscreener"] == {
        "error": "HTTP 503 for https://api.dexscreener.com/x",
        "not_checked": ["market data — HTTP 503 for https://api.dexscreener.com/x"],
    }
    assert result["market_data"] is False
    nameless, _code = scan(monkeypatch, SOL, (None, [], None), rug=rug_report())
    assert nameless["sources"]["dexscreener"]["error"] == "no pool found"


def test_rugcheck_down_reports_nothing_as_known() -> None:
    _flags, _notes, metrics = analyze_rugcheck({"_error": "HTTP 500"})
    assert metrics == {
        "score": None, "rugged": None, "mint_authority": None, "freeze_authority": None,
        "authorities_reported": False, "lp_locked_pct": None, "lp_pools_counted": 0,
        "lp_locked_deepest_pool_pct": None, "top10_pct": None, "insider_pct": None,
        "total_market_liquidity_usd": None, "available": False,
        "not_checked": ["contract and holders — RugCheck did not answer "
                        "(mint/freeze authority, LP lock, holder concentration)"],
    }
    assert analyze_rugcheck("not an object")[2]["available"] is False        # type: ignore[arg-type]


def test_each_authority_is_known_or_not_on_its_own() -> None:
    # a token block with nothing in it used to read "revoked" twice
    empty_block = rug_report(token={})
    del empty_block["mintAuthority"], empty_block["freezeAuthority"]
    flags, notes, metrics = analyze_rugcheck(empty_block)
    assert "revoked" not in "\n".join(notes) and flags == []
    assert metrics["not_checked"] == ["mint and freeze authority (RugCheck sent its summary only)"]
    # one of the two reported: that one is read, the other is listed
    only_mint = rug_report(token={"mintAuthority": None})
    del only_mint["mintAuthority"], only_mint["freezeAuthority"]
    flags, notes, metrics = analyze_rugcheck(only_mint)
    assert "Mint authority: revoked" in notes and "Freeze authority: not in RugCheck's answer" in notes
    assert metrics["not_checked"] == ["freeze authority (not in RugCheck's answer)"]
    assert metrics["authorities_reported"] is False
    only_top_level = {"mintAuthority": "Auth", "markets": rug_report()["markets"], "topHolders": rug_report()["topHolders"]}
    flags, notes, metrics = analyze_rugcheck(only_top_level)
    assert flags == ["Mint authority NOT revoked — dev can print more supply at will."]
    assert metrics["not_checked"] == ["freeze authority (not in RugCheck's answer)"]


def test_holders_without_a_share_are_not_zero_percent() -> None:
    for holders in ([{"owner": "a"}, {"owner": "b"}], [{"pct": None}], [{"pct": "n/a"}], "many", [None, 5]):
        flags, notes, metrics = analyze_rugcheck(rug_report(topHolders=holders))
        assert "Top holders: not reported" in notes and metrics["top10_pct"] is None
        assert metrics["not_checked"] == ["holder concentration (no holder list in RugCheck's answer)"]
    text = analyze_rugcheck(rug_report(topHolders=[{"pct": "60", "insider": True}, {"pct": 5}]))
    assert text[2]["top10_pct"] == 65.0 and text[2]["insider_pct"] == 60.0
    assert len(text[0]) == 2                             # top-10 and insiders


def test_a_token_rugcheck_calls_rugged_is_flagged_however_it_says_so() -> None:
    # anything but a plain no is a yes, the text "false" included (an answer that is not a plain no)
    for yes in (True, "true", "TRUE", 1, "yes", "false", [1], float("nan")):
        flags, _notes, metrics = analyze_rugcheck(rug_report(rugged=yes))
        assert flags == ["RugCheck marks this token as rugged."] and metrics["rugged"] is True, yes
    for no in (False, None, 0, "", [], {}):
        assert analyze_rugcheck(rug_report(rugged=no))[0] == [], no
    # it is read before anything else, so nothing after it can cost it
    wrecked = rug_report(rugged=True, topHolders=[{"pct": 10 ** 400}], markets="?", risks=5)
    assert analyze_rugcheck(wrecked)[0][0] == "RugCheck marks this token as rugged."


def test_a_figure_too_large_to_hold_is_a_huge_figure() -> None:
    assert [measure(x) for x in (5, 5.5, "12.5", " 3 ", -2)] == [5.0, 5.5, 12.5, 3.0, -2.0]
    assert [measure(x) for x in ("1e999", float("inf"), 10 ** 400, 1e305)] == [HUGE] * 4
    assert [measure(x) for x in ("-1e999", float("-inf"), -(10 ** 400))] == [-HUGE] * 3
    assert [measure(x) for x in (True, False)] == [1.0, 0.0]          # as arithmetic read them up to 0.7.2
    for junk in (None, "abc", "", [], {}, float("nan"), "nan", [1], {"a": 1}):
        assert measure(junk) is None, junk
    assert HUGE * 5000 < float("inf")                                  # sums over many pools stay finite


def test_true_and_false_are_found_where_figures_belong() -> None:
    keys = frozenset({"usd", "pct"})
    assert booleans_as_figures({"liquidity": {"usd": True}, "x": [{"pct": False}, {"pct": 3}], "usd": 5}, keys) == 2
    assert booleans_as_figures({"usd": 1, "other": True, "pct": "true"}, keys) == 0
    assert booleans_as_figures([True, {"usd": None}], keys) == 0
    deep: dict = {}
    node = deep
    for _ in range(50):
        node["a"] = {}
        node = node["a"]
    node["usd"] = True
    assert booleans_as_figures(deep, keys) == 0                         # it stops looking, it does not recurse for ever


def test_risk_levels() -> None:
    def risk(level, name="A risk"):
        return {"name": name, "level": level, "description": "words"}

    # information is not a flag, and it does not stop the risks after it from being read
    flags, notes, metrics = analyze_rugcheck(rug_report(risks=[risk("info"), "not a risk", risk("DANGER", "Second")]))
    assert flags == ["RugCheck risk: Second — words"]
    assert metrics["not_checked"] == ["1 entry in RugCheck's risk list that could not be read"]
    assert analyze_rugcheck(rug_report(risks=[risk("info"), risk("DANGER")]))[2]["not_checked"] == []
    assert analyze_rugcheck(rug_report(risks=[5, None]))[2]["not_checked"] == [
        "2 entries in RugCheck's risk list that could not be read"]
    for flagged in ("danger", "warn", "warning", " Warn "):
        assert len(analyze_rugcheck(rug_report(risks=[risk(flagged)]))[0]) == 1
    # a level this scan has never seen is neither dropped nor guessed at
    flags, notes, metrics = analyze_rugcheck(rug_report(risks=[risk("critical")]))
    assert flags == [] and "RugCheck risk: A risk — words (level 'critical')" in notes
    assert metrics["not_checked"] == ["a RugCheck risk of a level this scan does not know ('critical')"]
    # a level that is not even text
    assert analyze_rugcheck(rug_report(risks=[risk(5)]))[2]["not_checked"] == [
        "a RugCheck risk of a level this scan does not know ('5')"]
    flags, _notes, metrics = analyze_rugcheck(rug_report(risks="none"))
    assert flags == [] and metrics["not_checked"] == ["RugCheck's risk list (not a list in its answer)"]
    for absent in (None, []):
        assert analyze_rugcheck(rug_report(risks=absent))[2]["not_checked"] == []
    assert analyze_rugcheck(rug_report(risks=[risk(None), risk("")]))[2]["not_checked"] == []


def test_pools_in_shapes_the_lp_reading_must_survive() -> None:
    good = {"lp": {"lpLockedPct": 100, "lpLockedUSD": 100.0, "baseUSD": 50.0, "quoteUSD": 50.0}}
    one_figure = {"lp": {"lpLockedPct": 0, "lpLockedUSD": 0, "baseUSD": 900.0}}        # no quote side
    assert lp_locked_pct({"markets": [one_figure, good]}) == (100.0, 1)             # skipped, and the next is read
    assert lp_locked_pct({"markets": [{"lp": "x"}, None, 7, good]}) == (100.0, 1)
    assert lp_locked_pct({"markets": "many"}) == (None, 0)
    assert deepest_pool_locked_pct({"markets": [{"lp": "x"}, {"lp": {"lpLockedPct": "55"}}]}) == 55.0
    # locked dollars above pooled dollars (stale figures) never read above 100%
    over = {"lp": {"lpLockedUSD": 300.0, "baseUSD": 50.0, "quoteUSD": 50.0}}
    assert lp_locked_pct({"markets": [over]}) == (100.0, 1)


def test_an_analyzer_that_cannot_read_its_answer_ends_as_a_check_that_did_not_run(monkeypatch, capsys) -> None:
    def explode(rep):
        raise KeyError("a field nobody planned for")

    monkeypatch.setattr(scanner_runner, "analyze_rugcheck", explode)
    result, code = scan(monkeypatch, SOL, found(pair()), rug=rug_report())
    assert code == 3 and result["verdict"].startswith("INCOMPLETE")
    assert result["not_checked"] == ["contract and holders (RugCheck) — its answer could not be read (KeyError)"]
    assert result["sources"]["rugcheck"]["metrics"]["available"] is False
    # the other analyzers the same way, and a flag found elsewhere still stands
    monkeypatch.setattr(scanner_runner, "analyze_dexscreener", explode)
    result, code = scan(monkeypatch, SOL, found(pair()), rug=rug_report(rugged=True))
    assert result["market_data"] is True
    assert any("market data — its answer could not be read" in item for item in result["not_checked"])
    monkeypatch.setattr(scanner_runner, "analyze_honeypot", explode)
    result, code = scan(monkeypatch, EVM, found(pair(chain="base")), hp=honeypot_ok())
    assert code == 3 and len(result["not_checked"]) == 2
    monkeypatch.setattr(scanner_runner, "_analyze_exit_liquidity", explode)
    result, code = scan(monkeypatch, EVM, found(pair(chain="base")), hp=honeypot_ok(), buy_size_usd=50.0)
    assert any("exit-liquidity simulator — its answer could not be read" in item for item in result["not_checked"])


@pytest.mark.parametrize("size", [-100.0, 0.0, float("nan"), float("inf")])
def test_a_buy_size_that_is_no_size_is_a_check_that_did_not_run(monkeypatch, size) -> None:
    result, code = scan(monkeypatch, SOL, found(pair()), rug=rug_report(), buy_size_usd=size)
    assert code == 3 and "exit_simulator" not in result["sources"]
    assert len(result["not_checked"]) == 1 and result["not_checked"][0].startswith("price impact (a buy size of")


def test_a_simulation_that_gives_no_figure_did_not_run(monkeypatch) -> None:
    # a fee of 200% leaves nothing to swap: no tokens out, no price impact
    result, code = scan(monkeypatch, SOL, found(pair()), rug=rug_report(), buy_size_usd=50.0,
                        fee_bps_override=20_000)
    block = result["sources"]["exit_simulator"]
    assert block["metrics"]["supported"] is False and code == 3
    assert any("gave no price impact" in note for note in block["notes"])
    assert result["not_checked"] == ["price impact of a $50.00 buy (the pool's reserves gave no figure)"]


def test_the_chain_of_a_solana_mint_with_no_pool_and_of_a_chain_that_was_asked_for(monkeypatch) -> None:
    result, _code = scan(monkeypatch, SOL, dead(), rug=rug_report())
    assert (result["chain"], result["chain_type"], result["market_data"]) == ("solana", "solana", False)
    result, _code = scan(monkeypatch, SOL, dead(), rug=rug_report(), chain="base")
    assert result["chain"] == "base"                    # what was asked for is not overridden
    result, _code = scan(monkeypatch, SOL, found(pair()), rug=rug_report())
    assert result["market_data"] is True


def test_the_lookup_error_is_printed_in_text_mode_and_kept_out_of_json(monkeypatch, capsys) -> None:
    monkeypatch.setattr(scanner_runner, "fetch_dex_pairs", lambda a, c=None: dead("the source is down"))
    monkeypatch.setattr(scanner_runner, "fetch_rugcheck", lambda m: rug_report())
    memecheck.run_token(SOL)
    assert "[DexScreener] the source is down" in capsys.readouterr().out
    memecheck.run_token(SOL, as_json=True)
    assert capsys.readouterr().out == ""                # the caller prints the JSON; nothing else may


def test_pool_lists_in_shapes_the_lookup_must_survive(monkeypatch) -> None:
    answers = iter([{"pairs": {"a": 1}}, {"pairs": [None, 5, "x"]},
                    {"pairs": [pair(chainId=1, liquidity=5), pair(chain="base", liquidity={"usd": "9"})]}])
    monkeypatch.setattr(sources_mod, "get_json", lambda url, timeout=15: next(answers))
    assert fetch_dexscreener(EVM)[2].startswith("No DEX pairs found")
    assert fetch_dexscreener(EVM)[2].startswith("No DEX pairs found")
    primary, pairs, err = fetch_dexscreener(EVM)        # a numeric chain id and a bare-number liquidity
    assert err is None and primary["chainId"] == "base" and len(pairs) == 1


def test_geckoterminal_answers_in_odd_shapes_fall_through(monkeypatch) -> None:
    good_pool = {"attributes": {"base_token_price_usd": "0.5", "base_token_price_native_currency": "0.005",
                                "reserve_in_usd": "2000", "name": "T / SOL", "address": "PoolAddr"},
                 "relationships": {}}
    answers = iter([[], {"data": {"a": 1}}, {"data": [None, "x", {"attributes": "?"}]},
                    {"data": [{"attributes": {"base_token_price_usd": "0.5"}}]}, {"data": [good_pool]}])
    monkeypatch.setattr(gt_mod, "get_json", lambda url, timeout=15: next(answers))
    primary, pairs, err = gt_mod.fetch_geckoterminal(SOL)     # five networks tried in turn
    assert err is None and primary["pairAddress"] == "PoolAddr" and primary["chainId"] == "arbitrum"
    assert primary["txns"] == {}                               # counts GT did not give are not zeros
    counted = dict(good_pool, attributes=dict(good_pool["attributes"], transactions={"h24": {"buys": 3, "sells": 4}}))
    assert gt_mod._gt_pool_to_ds_pair(counted, "solana")["txns"] == {"h24": {"buys": 3, "sells": 4}}
    # Counts that are not counts. 0.7.2 read each as `int(x or 0)`: "" and [] were no trades.
    # The fifth review: reading them strictly dropped the whole pool, and with it every flag
    # the pool raised (a thin, young pool came out as NO DATA).
    def counts_of(buys: object, sells: object) -> object:
        odd = {"attributes": dict(good_pool["attributes"], transactions={"h24": {"buys": buys, "sells": sells}})}
        return gt_mod._gt_pool_to_ds_pair(odd, "solana")["txns"]

    assert counts_of(7, "") == {"h24": {"buys": 7, "sells": 0}} == counts_of(7, []) == counts_of(7.9, {})
    assert counts_of("12", False) == {"h24": {"buys": 12, "sells": 0}}
    # text that is no number, infinity: that side is unknown, the other is kept, and so is the pool
    assert counts_of("x", 1) == {"h24": {"sells": 1}} and counts_of(3, float("inf")) == {"h24": {"buys": 3}}
    assert counts_of("x", float("nan")) == {} and counts_of(None, None) == {}
    # one side stated, the other not: the side that is there counts (the fifth review's follow-up:
    # buys missing and 2,000 sells lost the sell-pressure flag 0.7.2 raised)
    assert counts_of(None, 2000) == {"h24": {"sells": 2000}} and counts_of(7, None) == {"h24": {"buys": 7}}


def test_the_rate_limit_label_is_not_given_to_words_that_contain_rate() -> None:
    from memecheck.common.analyzers import _classify_honeypot_error

    assert _classify_honeypot_error({"_error": "HTTP 429 for https://api.honeypot.is/x"}).startswith("rate-limited")
    assert _classify_honeypot_error({"error": "Rate limit exceeded"}).startswith("rate-limited")
    assert _classify_honeypot_error({"error": "token migrated to a new contract"}) == "token migrated to a new contract"
    assert _classify_honeypot_error({"_error": "URLError: <urlopen error timed out>"}) == "request timed out"


# ----------------------------- no shape of answer may crash a scan ----------

JUNK = [None, 5, -1, 0, 1, "x", "12.5", "", [], {}, [None], [1, "a"], {"a": 1}, True, False,
        float("nan"), float("inf"), 1e30, "nan", 10 ** 400, "1e999", "true", "false"]


def _mangle(value, rng, depth=0):
    """A copy of a payload with some of its parts replaced by junk, at random."""
    if rng.random() < 0.12:
        return rng.choice(JUNK)
    if isinstance(value, dict):
        out = {}
        for key, inner in value.items():
            if rng.random() < 0.06:
                continue                        # the key is simply not there
            out[key] = _mangle(inner, rng, depth + 1)
        return out
    if isinstance(value, list):
        return [_mangle(inner, rng, depth + 1) for inner in value]
    return value


def test_no_shape_of_answer_ends_a_scan_in_a_traceback(monkeypatch) -> None:
    """Thousands of answers with fields missing or replaced by junk, through the whole
    scan and through the real pool lookup. Each must end with a verdict and one of the
    four exit codes; a crash would exit 1, which means "red flags"."""
    import random

    rng = random.Random(20261228)
    risky_report = rug_report(risks=[{"name": "A risk", "level": "danger", "description": "words"}], rugged=False)
    codes = {0: 0, 1: 0, 2: 0, 3: 0}
    for i in range(1500):
        solana = i % 2 == 0
        pairs = _mangle([pair(), pair(dex="orca", usd=9_000.0)], rng)
        dex = (pairs[0], pairs, None) if isinstance(pairs, list) and pairs and isinstance(pairs[0], dict) else dead()
        result, code = scan(
            monkeypatch, SOL if solana else EVM, dex,
            rug=_mangle(risky_report if i % 3 else rug_report(), rng),
            hp=_mangle(honeypot_ok(), rng),
            chain=None if solana else "ethereum",
            buy_size_usd=rng.choice([None, 50.0]),
        )
        assert code in codes and isinstance(result["verdict"], str) and result["verdict"]
        assert result["complete"] is (not result["not_checked"])
        if code == 0:
            assert result["not_checked"] == [] and result["flags"] == []
        codes[code] += 1
    assert all(count > 0 for count in codes.values()), codes     # every outcome was reached

    # and the lookup itself, fed the same kind of thing
    for i in range(600):
        answer = _mangle({"schemaVersion": "1.0.0", "pairs": [pair(chain="ethereum"), pair(chain="base")]}, rng)
        monkeypatch.setattr(sources_mod, "get_json", lambda url, timeout=15, answer=answer: answer)
        primary, found_pairs, err = fetch_dexscreener(EVM, rng.choice([None, "eth", "base", "nowhere"]))
        assert (primary is None) == (err is not None)


def test_each_analyzer_reads_malformed_answers_without_help(monkeypatch) -> None:
    """The same kind of junk, straight into each analyzer, without the scan's last-line
    catch around it. They must cope on their own; the catch is for what nobody thought of."""
    import random

    from memecheck.common import cex_health, jupiter
    from memecheck.monitor.source import _event_from_pair, _ResolvedPool

    monkeypatch.setattr(jupiter, "get_json", lambda url, timeout=10: {"_error": "offline"})
    rng = random.Random(7)
    pool = _ResolvedPool("base", "0xpool", "T", "USDC", "uniswap")
    ticker = {"symbol": "PF_XRPUSD", "markPrice": 1.0, "indexPrice": 1.0, "last": 1.0, "bid": 0.9999,
              "ask": 1.0001, "vol24h": 9e6, "openInterest": 5e6, "change24h": 1.0, "fundingRate": 1e-7,
              "fundingRatePrediction": 1e-7}
    report = rug_report(risks=[{"name": "r", "level": "danger", "description": "d"}])
    ran = 0
    for _ in range(2500):
        pairs = _mangle([pair(), pair(dex="orca", usd=9_000.0)], rng)
        if isinstance(pairs, list) and pairs and isinstance(pairs[0], dict):
            flags, _notes, metrics = analyze_dexscreener(pairs[0], pairs)
            assert isinstance(metrics["not_checked"], list)
            scanner_runner._analyze_exit_liquidity(pairs[0], 50.0, 5.0, rng.choice([None, 30, 0]))
            _event_from_pair(pairs[0], pool)
            ran += 1
        assert isinstance(analyze_rugcheck(_mangle(report, rng))[2]["not_checked"], list)
        assert isinstance(analyze_honeypot(_mangle(honeypot_ok(), rng))[2]["not_checked"], list)
        mangled_ticker = _mangle(ticker, rng)
        if isinstance(mangled_ticker, dict):
            _f, _n, metrics = cex_health.analyze_cex_perp(mangled_ticker, side=rng.choice([None, "long", "short"]))
            assert isinstance(metrics["not_checked"], list)
    assert ran > 1500


# ----------------------------- never milder than 0.7.2 on a yes -------------


@pytest.mark.parametrize("yes", [True, 1, "true", "yes", [1], "TRUE", 2, "false", "0", "nan", float("nan"),
                                 float("inf"), {"a": 1}, [None], -1])
def test_a_honeypot_verdict_that_is_not_a_plain_no_is_a_honeypot(monkeypatch, yes) -> None:
    """0.7.2 treated anything but false, null, 0 and empty as a honeypot: the text
    "false" and not-a-number included. Reading those as "no verdict" turned a
    HONEYPOT (no plan from `prep`) into INCOMPLETE or RISKY (a plan is printed)."""
    trap = honeypot_ok(honeypotResult={"isHoneypot": yes, "honeypotReason": "cannot sell"})
    flags, notes, metrics = analyze_honeypot(trap)
    assert flags == ["HONEYPOT: you can buy but not sell — cannot sell."] and metrics["is_honeypot"] is True
    result, code = scan(monkeypatch, EVM, found(pair(chain="ethereum")), hp=trap)
    assert (result["verdict"], code) == ("HONEYPOT — do not buy", 2)


def test_what_was_found_is_kept_when_the_rest_cannot_be_read(monkeypatch) -> None:
    """A honeypot verdict followed by a tax figure of 401 digits used to end in a
    traceback (no plan). It must not end as 'no red flags in what could be checked'."""
    trap = honeypot_ok(honeypotResult={"isHoneypot": True, "honeypotReason": "cannot sell"},
                       simulationResult={"buyTax": 0, "sellTax": 10 ** 400})
    result, code = scan(monkeypatch, EVM, found(pair(chain="ethereum")), hp=trap)
    assert (result["verdict"], code) == ("HONEYPOT — do not buy", 2)

    # and for a failure nobody foresaw: something inside the analyzer raises part-way
    from memecheck.common import analyzers

    real_number = analyzers.measure

    def number_that_breaks(x):
        if x == "boom":
            raise RuntimeError("a field nobody planned for")
        return real_number(x)

    monkeypatch.setattr(analyzers, "measure", number_that_breaks)
    trap = honeypot_ok(honeypotResult={"isHoneypot": True}, simulationResult={"sellTax": "boom"})
    flags, _notes, metrics = analyze_honeypot(trap)
    assert len(flags) == 1 and flags[0].startswith("HONEYPOT") and metrics["is_honeypot"] is True
    assert metrics["not_checked"] == ["the rest of honeypot.is's answer — the answer could not be read (RuntimeError)"]
    result, code = scan(monkeypatch, EVM, found(pair(chain="ethereum")), hp=trap)
    assert (result["verdict"], code) == ("HONEYPOT — do not buy", 2)

    held = {"mintAuthority": "A", "token": {"mintAuthority": "A", "freezeAuthority": "F"}}
    report = rug_report(rugged=True, markets=[{"lp": {"lpLockedPct": 0}}], topHolders=[{"pct": "boom"}], **held)
    flags, _notes, metrics = analyze_rugcheck(report)
    assert len(flags) == 4          # rugged, mint, freeze and the LP lock, all read before the holders
    assert metrics["not_checked"] == ["the rest of RugCheck's answer — the answer could not be read (RuntimeError)"]
    result, code = scan(monkeypatch, SOL, found(pair()), rug=report)
    assert (result["verdict"], code) == ("HARD PASS", 1)

    monkeypatch.setattr(analyzers, "raw_number", number_that_breaks)     # the reader the pools' figures go through
    broken = pair(liquidity={"usd": "boom"})
    flags, _notes, metrics = analyze_dexscreener(broken, [broken])
    assert flags == [] and metrics["liquidity_usd"] is None
    assert metrics["not_checked"] == ["the rest of the market data — the answer could not be read (RuntimeError)"]


SOL_MINT = "So11111111111111111111111111111111111111112"


def thin_solana_pool() -> dict:
    """A pool with about $1,700 on the quote side: a $500 buy moves its price by a third."""
    return pair(liquidity={"usd": 3334.0, "base": 1e6, "quote": 10.0},
                baseToken={"symbol": "TOK", "address": "TokenMint"},
                quoteToken={"symbol": "SOL", "address": SOL_MINT})


def test_a_price_impact_flag_survives_whatever_jupiter_answers(monkeypatch) -> None:
    from memecheck.common import jupiter

    def flags_with(jupiter_answer):
        monkeypatch.setattr(jupiter, "get_json", lambda url, timeout=10: jupiter_answer)
        result, code = scan(monkeypatch, SOL, found(thin_solana_pool()), rug=rug_report(), buy_size_usd=500.0)
        return result["sources"]["exit_simulator"], code

    block, code = flags_with({"_error": "HTTP 503"})
    assert len(block["flags"]) == 1 and "moves the price" in block["flags"][0] and code == 1
    baseline = block["flags"]
    for answer in ([1, 2], "text", 5, {"outAmount": "x"}, {"outAmount": 10 ** 400, "priceImpactPct": "1e999"},
                   {"outAmount": 5, "priceImpactPct": float("nan")}, {"outAmount": 5, "routePlan": 7}):
        block, code = flags_with(answer)
        assert block["flags"] == baseline and code == 1, answer
        assert block["metrics"]["supported"] is True and "not_checked" not in block["metrics"]

    def explode(**kwargs):
        raise RuntimeError("the quote helper itself fails")

    monkeypatch.setattr(jupiter, "estimate_realistic_buy_for_solana", explode)
    result, code = scan(monkeypatch, SOL, found(thin_solana_pool()), rug=rug_report(), buy_size_usd=500.0)
    block = result["sources"]["exit_simulator"]
    assert block["flags"] == baseline and code == 1
    # the single-pool result stands as it is: a second opinion that failed is no check that did not run
    assert block["metrics"]["supported"] is True and "not_checked" not in block["metrics"]


@pytest.mark.parametrize("answer", [
    [1, 2], "text", 5, None, True, {"_error": "HTTP 503"}, {"outAmount": "x"}, {"outAmount": 0}, {"outAmount": -5},
    {"outAmount": 5, "priceImpactPct": 10 ** 400}, {"outAmount": 5, "priceImpactPct": "1e999"},
    {"outAmount": 5, "priceImpactPct": float("nan")}, {"outAmount": 5, "priceImpactPct": [1]},
    {"outAmount": 5, "priceImpactPct": "0.1", "inAmount": "many"}, {"outAmount": 5, "routePlan": 7},
])
def test_no_jupiter_answer_makes_the_quote_reader_raise(monkeypatch, answer) -> None:
    from memecheck.common import jupiter

    monkeypatch.setattr(jupiter, "get_json", lambda url, timeout=10: answer)
    assert jupiter.fetch_jupiter_quote("So1", "Tok", 1_000_000) is None
    assert jupiter.fetch_jupiter_quote("So1", "Tok", 0) is None          # nothing to quote: no request at all


def test_a_jupiter_quote_is_read(monkeypatch) -> None:
    from memecheck.common import jupiter

    good = {"inputMint": "a", "outputMint": "b", "inAmount": "1000", "outAmount": "900",
            "priceImpactPct": "0.0125", "routePlan": [1, 2]}
    monkeypatch.setattr(jupiter, "get_json", lambda url, timeout=10: good)
    quote = jupiter.fetch_jupiter_quote("a", "b", 1000)
    assert (quote.out_amount, quote.in_amount, quote.route_hops) == (900, 1000, 2)
    assert quote.price_impact_pct == pytest.approx(1.25)


def test_small_buy_sizes_and_the_edges_of_the_fee_are_simulated(monkeypatch) -> None:
    for size in (1.0, 0.5):
        result, _code = scan(monkeypatch, SOL, found(pair()), rug=rug_report(), buy_size_usd=size)
        assert result["sources"]["exit_simulator"]["metrics"]["supported"] is True and result["not_checked"] == []
    result, _code = scan(monkeypatch, SOL, found(pair()), rug=rug_report(), buy_size_usd=50.0, fee_bps_override=9_999)
    assert result["sources"]["exit_simulator"]["metrics"]["supported"] is True


# ----------------------------- partly unreadable answers --------------------


def test_holders_some_of_whom_have_no_readable_share() -> None:
    nine_unreadable = [{"pct": 9.0}] + [{"owner": "x"} for _ in range(9)]
    flags, notes, metrics = analyze_rugcheck(rug_report(topHolders=nine_unreadable))
    assert flags == [] and metrics["top10_pct"] == 9.0
    assert "Top 10 holders: at least 9.0% of supply" in notes
    assert metrics["not_checked"] == ["holder concentration (9 of the top 10 holders have no readable share)"]
    # what can be read is already over the line: the flag is raised and nothing is left open
    heavy = [{"pct": 60.0}] + [{"owner": "x"} for _ in range(9)]
    flags, notes, metrics = analyze_rugcheck(rug_report(topHolders=heavy))
    assert flags == ["Top 10 wallets hold 60% — one coordinated dump ends it."] and metrics["not_checked"] == []
    # an entry that is not even an object is a holder whose share could not be read
    mixed = [{"pct": 9.0}, "wallet", None, 7]
    flags, notes, metrics = analyze_rugcheck(rug_report(topHolders=mixed))
    assert metrics["not_checked"] == ["holder concentration (3 of the top 4 holders have no readable share)"]
    flags, notes, metrics = analyze_rugcheck(rug_report(topHolders=["wallet", None]))
    assert "Top holders: not reported" in notes
    assert metrics["not_checked"] == ["holder concentration (no holder list in RugCheck's answer)"]
    # the insider mark counts unless it is a plain no, as it always did
    marked = [{"pct": 30.0, "insider": "false"}, {"pct": 5.0, "insider": 0}, {"pct": 5.0, "insider": None}]
    flags, _notes, metrics = analyze_rugcheck(rug_report(topHolders=marked))
    assert metrics["insider_pct"] == 30.0 and flags == ["Flagged insider wallets hold ~30%."]
    # an unreadable share counts as nothing, not as one percent
    eleven = [{"pct": 5.0} for _ in range(10)] + [{"pct": 40.0, "insider": "yes"}, {"pct": None, "insider": True}]
    flags, _notes, metrics = analyze_rugcheck(rug_report(topHolders=eleven))
    assert (metrics["top10_pct"], metrics["insider_pct"]) == (50.0, 40.0)
    assert flags == ["Flagged insider wallets hold ~40%."]      # exactly 50% is not above 50%


def test_pools_without_transaction_counts_are_said_to_be_left_out() -> None:
    silent, counted = pair(txns={}), pair(txns={"h24": {"buys": 100, "sells": 110}})
    flags, notes, metrics = analyze_dexscreener(counted, [counted, silent, silent])
    assert "2 of 3 pools report no transaction counts; the balance covers the rest." in notes
    assert (metrics["buys_24h"], metrics["sells_24h"]) == (100, 110) and metrics["not_checked"] == []
    half = pair(txns={"h24": {"buys": 100, "sells": "many"}})         # one side unreadable
    assert analyze_dexscreener(half, [half])[2]["not_checked"] == ["buy/sell balance (1 pool gave only one of the two counts)"]


def test_sells_without_readable_buys_still_count_as_sells() -> None:
    """0.7.2 summed each side over the pools that gave it. A pool with 500 sells and
    buys it could not read added 500 sells and no buys, and the flag was raised.
    Leaving that pool out of both sums would lose the flag."""
    lopsided = pair(txns={"h24": {"buys": [], "sells": 500}})
    even = pair(txns={"h24": {"buys": 100, "sells": 100}})
    flags, notes, metrics = analyze_dexscreener(even, [even, lopsided])
    assert "Sells heavily outpacing buys — distribution underway." in flags
    assert (metrics["buys_24h"], metrics["sells_24h"]) == (100, 600) and metrics["not_checked"] == []
    assert "1 pool gave only one of the two counts; the other was taken as nothing." in notes
    # the other way round it cannot raise the flag, and says the balance is not established
    lopsided = pair(txns={"h24": {"buys": 500, "sells": None}})
    flags, notes, metrics = analyze_dexscreener(even, [even, lopsided])
    assert flags == [] and metrics["not_checked"] == ["buy/sell balance (1 pool gave only one of the two counts)"]


def test_a_negative_share_or_tax_is_not_a_reading() -> None:
    # a negative share would hide the shares around it in the sum
    flags, notes, metrics = analyze_rugcheck(rug_report(topHolders=[{"pct": 60.0}, {"pct": -30.0}]))
    assert metrics["top10_pct"] == 60.0 and flags == ["Top 10 wallets hold 60% — one coordinated dump ends it."]
    flags, notes, metrics = analyze_rugcheck(rug_report(topHolders=[{"pct": 20.0}, {"pct": -30.0}]))
    assert flags == [] and metrics["not_checked"] == ["holder concentration (1 of the top 2 holders have no readable share)"]
    for negative in (-1, "-1e999", -0.5):
        flags, notes, metrics = analyze_honeypot(honeypot_ok(simulationResult={"buyTax": 0, "sellTax": negative}))
        assert flags == [] and metrics["not_checked"] == ["sell tax (a negative figure in honeypot.is's answer)"], negative


def test_one_authority_reported_and_the_other_not() -> None:
    only_freeze = rug_report(token={"freezeAuthority": None})
    del only_freeze["mintAuthority"], only_freeze["freezeAuthority"]
    flags, notes, metrics = analyze_rugcheck(only_freeze)
    assert "Freeze authority: revoked" in notes and "Mint authority: not in RugCheck's answer" in notes
    assert metrics["not_checked"] == ["mint authority (not in RugCheck's answer)"] and flags == []


def test_the_sell_tax_ceiling_is_ten_percent_exactly() -> None:
    at = analyze_honeypot(honeypot_ok(simulationResult={"buyTax": 0, "sellTax": 10}))
    above = analyze_honeypot(honeypot_ok(simulationResult={"buyTax": 0, "sellTax": 10.01}))
    assert at[0] == [] and above[0] == ["Sell tax 10.0% — the contract skims you on exit."]


# ----------------------------- liquidity when DexScreener has no figure -----


def curve_pool() -> dict:
    return {k: v for k, v in pair(dex="pumpfun").items() if k != "liquidity"}


def test_rugchecks_liquidity_figure_stands_in_when_dexscreener_has_none(monkeypatch) -> None:
    """Eight pump.fun tokens taken from DexScreener's latest profiles on 2026-12-28
    (tests/fixtures/pumpfun_liquidity_2026-12-28.json): none of their pools had a
    DexScreener liquidity figure, and RugCheck listed one pump_fun market for each, with
    $1,373 to $3,590 in it. RugCheck's `totalMarketLiquidity` is the dollars on both
    sides of all the pools it lists, the same notion as DexScreener's figure. The
    thin-liquidity check runs on it when DexScreener gives nothing."""
    result, code = scan(monkeypatch, SOL, found(curve_pool()), rug=rug_report(totalMarketLiquidity=4817.0))
    assert result["flags"] == ["Thin liquidity ($4.82K, RugCheck's figure) — you ARE the slippage on the way out."]
    assert result["not_checked"] == [] and code == 1
    assert "Liquidity in the pools RugCheck lists: $4.82K" in result["sources"]["rugcheck"]["notes"]
    # enough of it: no flag, and the check has run
    result, code = scan(monkeypatch, SOL, found(curve_pool()), rug=rug_report(totalMarketLiquidity=50_000.0))
    assert (result["flags"], result["not_checked"], code) == ([], [], 0)
    # RugCheck has no figure either: still not checked
    result, code = scan(monkeypatch, SOL, found(curve_pool()), rug=rug_report())
    assert result["not_checked"] == ["liquidity size (no pool reports a figure)"] and code == 3
    # DexScreener has a figure: RugCheck's is not consulted
    result, code = scan(monkeypatch, SOL, found(pair()), rug=rug_report(totalMarketLiquidity=10.0))
    assert result["flags"] == [] and code == 0


def test_a_token_no_one_lists_a_pool_for_is_still_checked_for_thin_liquidity(monkeypatch) -> None:
    result, code = scan(monkeypatch, SOL, dead("No DEX pairs found"), rug=rug_report(totalMarketLiquidity=905.0))
    assert result["flags"] == ["Thin liquidity ($905.00, RugCheck's figure) — you ARE the slippage on the way out."]
    assert result["market_data"] is False and code == 1
    assert result["not_checked"] == ["market data — No DEX pairs found"]


# ----------------------------- figures no market has ------------------------


def test_reserves_are_derived_only_from_positive_finite_figures() -> None:
    from memecheck.common.liquidity_math import derive_reserves

    good = {"priceUsd": "0.5", "priceNative": "0.005", "liquidity": {"usd": 2000.0, "base": 2000.0, "quote": 10.0}}
    assert derive_reserves(good) == (2000.0, 10.0, 100.0)
    nan, inf = float("nan"), float("inf")
    for name in ("priceUsd", "priceNative"):
        for odd in (nan, inf, -1.0, 0, "abc", "1e999", 10 ** 400, None, [1], True):      # -1.0: one price negative
            if odd is True:
                continue            # float(True) is 1.0: a price of one, as it always was
            assert derive_reserves({**good, name: odd}) is None, (name, odd)
    # reserves that are not figures: the dollar figure is used, as for a pool that states none
    for base, quote in ((nan, 10.0), (2000.0, inf), (-2000.0, 10.0), (2000.0, -10.0), ("x", 10.0)):
        assert derive_reserves({**good, "liquidity": {"usd": 2000.0, "base": base, "quote": quote}}) == (
            pytest.approx(2000.0), pytest.approx(10.0), pytest.approx(100.0))
    for usd in (nan, inf, -5, "1e999", "abc", 0, None):
        assert derive_reserves({**good, "liquidity": {"usd": usd}}) is None, usd
    # Two negative prices still price the quote token at a positive figure. 0.7.2 ran its
    # price-impact check on such an answer and flagged it, so they are let through.
    assert derive_reserves({**good, "priceUsd": "-0.5", "priceNative": "-0.005"}) == (2000.0, 10.0, 100.0)
    assert derive_reserves({**good, "priceUsd": "-0.5", "priceNative": "-0.005", "liquidity": {"usd": 2000.0}}) == (
        pytest.approx(2000.0), pytest.approx(10.0), pytest.approx(100.0))
    # one negative price gives a negative quote price: nothing to simulate on
    assert derive_reserves({**good, "priceUsd": "-0.5"}) is None
    assert derive_reserves({**good, "priceNative": "-0.005"}) is None
    # two positive prices whose quotient is not a number a market has
    assert derive_reserves({**good, "priceUsd": "1e300", "priceNative": "1e-300"}) is None       # overflows
    assert derive_reserves({**good, "priceUsd": "1e-300", "priceNative": "1e300"}) is None       # underflows to zero


def test_a_simulation_that_cannot_be_finished_is_listed_as_not_run(monkeypatch) -> None:
    def explode(*args, **kwargs):
        raise ArithmeticError("something in the pool arithmetic")

    monkeypatch.setattr(scanner_runner, "max_safe_buy_usd", explode)
    result, code = scan(monkeypatch, SOL, found(pair()), rug=rug_report(), buy_size_usd=50.0)
    assert code == 3 and result["flags"] == [] and result["verdict"].startswith("INCOMPLETE")
    assert result["not_checked"] == ["the rest of the exit-liquidity simulation — the answer could not be read (ArithmeticError)"]
    assert result["sources"]["exit_simulator"]["metrics"]["supported"] is False


def test_an_exchange_figure_too_large_to_hold_still_raises_its_flag() -> None:
    """0.7.2 read "1e999" as infinity and flagged the funding rate as extreme."""
    from memecheck.common.cex_health import analyze_cex_perp, make_cex_verdict

    ticker = {"symbol": "PF_XRPUSD", "markPrice": 1.0, "indexPrice": 1.0, "last": 1.0, "bid": 0.9999, "ask": 1.0001,
              "vol24h": 9e7, "openInterest": 5e7, "change24h": 0.5, "fundingRate": 0.0, "fundingRatePrediction": 0.0}
    assert analyze_cex_perp(ticker)[0] == []
    for huge in ("1e999", float("inf"), 10 ** 400):
        flags, notes, metrics = analyze_cex_perp({**ticker, "fundingRate": huge})
        assert any(flag.startswith("Funding extreme") for flag in flags), huge
        assert all(len(line) < 200 for line in notes + flags)
        moved = analyze_cex_perp({**ticker, "change24h": huge})[0]
        assert moved and make_cex_verdict(moved, []) != make_cex_verdict([], [])
    # not-a-number is still "not in the ticker"
    flags, _notes, metrics = analyze_cex_perp({**ticker, "fundingRate": float("nan")})
    assert flags == [] and "funding rate (not in the ticker)" in metrics["not_checked"]


def test_figures_beyond_any_market_are_printed_short() -> None:
    from memecheck.common.format import HUGE, fmt_num, fmt_usd, pct

    assert (fmt_usd(1234.5), fmt_usd(2_500_000), fmt_usd(None), fmt_usd(float("nan"))) == ("$1.23K", "$2.50M", "n/a", "n/a")
    assert fmt_usd(HUGE) == "$1e+300" and fmt_usd(-HUGE) == "$-1e+300" and fmt_usd(9.99e14) == "$999000.00B"
    assert (pct(12.345), pct(None), pct(HUGE)) == ("12.3%", "n/a", "1e+300%")
    assert (fmt_num(3.14159, ".2f"), fmt_num(12, "d"), fmt_num(int(HUGE), "d")) == ("3.14", "12", "1e+300")


# ----------------------------- the third review of 0.8.0 --------------------


def two_chain_token(bsc_liquidity) -> tuple[dict, dict]:
    eth = {**pair(chain="ethereum"), "pairAddress": "0xeth"}
    bsc = {**pair(chain="bsc"), "pairAddress": "0xbsc", "liquidity": {"usd": bsc_liquidity}}
    return eth, bsc


@pytest.mark.parametrize("bsc_liquidity", ["1e999", float("inf"), 10 ** 400])
def test_pools_are_put_in_order_by_the_figure_as_the_checks_read_it(monkeypatch, bsc_liquidity) -> None:
    """The order of the pools decides which chain a token is scanned on. A liquidity of
    1e999 put a pool first in 0.7.2; read as "no figure" it would put it last, the scan
    would go to another chain, and a honeypot on this one would not be asked about."""
    from memecheck.common import sources

    eth, bsc = two_chain_token(bsc_liquidity)
    assert sources._liq_of(bsc) > sources._liq_of(eth) > 0
    monkeypatch.setattr(sources, "get_json", lambda url, timeout=15: {"pairs": [eth, bsc]})
    primary, pairs, err = sources.fetch_dex_pairs(EVM, None)
    assert err is None and primary["chainId"] == "bsc" and [p["chainId"] for p in pairs] == ["bsc"]


def test_a_liquidity_of_true_orders_a_pool_as_one_dollar() -> None:
    from memecheck.common import sources

    assert sources._liq_of({"liquidity": {"usd": True}}) == 1.0
    assert sources._liq_of({"liquidity": {"usd": False}}) == 0.0 == sources._liq_of({"liquidity": "deep"}) == sources._liq_of({})
    assert sources._liq_of({"liquidity": {"usd": "12.5"}}) == 12.5


def test_the_pools_sort_on_the_figure_as_it_came(monkeypatch) -> None:
    """Three orderings the float of the figure gets differently from 0.7.2, which sorted
    on the figure as given. Each one sent the scan to another chain and lost a honeypot."""
    from memecheck.common import sources

    nan = float("nan")
    key = sources._liq_of({"liquidity": {"usd": nan}})
    assert key != key                                           # not-a-number stays what it is
    assert sources._liq_of({"liquidity": {"usd": 2 ** 53 + 1}}) > sources._liq_of({"liquidity": {"usd": float(2 ** 53)}})
    assert sources._liq_of({"liquidity": {"usd": float("inf")}}) > sources._liq_of({"liquidity": {"usd": 10 ** 400}})

    def first_chain(*pools) -> str:
        monkeypatch.setattr(sources, "get_json", lambda url, timeout=15: {"pairs": list(pools)})
        primary, pairs, err = sources.fetch_dex_pairs(EVM, None)
        assert err is None
        return primary["chainId"]

    def on(chain, liquidity) -> dict:
        return {**pair(chain=chain), "pairAddress": "0x" + chain, "liquidity": {"usd": liquidity}}

    # a pool listed first with a liquidity of not-a-number stays first, as it did
    assert first_chain(on("bsc", nan), on("ethereum", 80_000.0)) == "bsc"
    # infinity is above a whole number of 401 digits
    assert first_chain(on("ethereum", 10 ** 400), on("bsc", float("inf"))) == "bsc"
    # 9007199254740993 is above 9007199254740992.0, though they are the same float
    assert first_chain(on("ethereum", float(2 ** 53)), on("base", 2 ** 53 + 1)) == "base"


@pytest.mark.parametrize("buys, sells, flagged", [(10.0, 15.9, True), (0.2, 0.5, True), (10.0, 15.0, False),
                                                  (10, 16, True), (0.4, 0.5, False), (1e301, 2e301, True)])
def test_transaction_counts_are_compared_as_read(buys, sells, flagged) -> None:
    """Cut to whole numbers first, 15.9 sells against 10 buys is 15 against 10: not over
    the ratio of 1.5. 0.7.2 compared them as they came."""
    odd = pair(txns={"h24": {"buys": buys, "sells": sells}})
    flags, notes, metrics = analyze_dexscreener(odd, [odd])
    assert ("Sells heavily outpacing buys — distribution underway." in flags) is flagged
    assert metrics["not_checked"] == [] and isinstance(metrics["buys_24h"], int)
    assert any(note.startswith("24h txns: ") for note in notes)


def test_a_geckoterminal_count_too_large_to_be_a_whole_number_is_no_traceback() -> None:
    from memecheck.common import geckoterminal

    good = {"id": "eth_0xpool", "attributes": {
        "address": "0xpool", "name": "TOK / WETH", "base_token_price_usd": "0.5",
        "base_token_price_native_currency": "0.0002", "reserve_in_usd": "90000",
        "volume_usd": {"h24": "40000"}, "transactions": {"h24": {"buys": 50, "sells": 50}},
        "pool_created_at": "2024-01-01T00:00:00Z", "fdv_usd": "900000", "market_cap_usd": None}}
    assert geckoterminal._gt_pool_to_ds_pair(good, "eth") is not None
    for huge in (float("inf"), "1e999"):
        odd = {**good, "attributes": {**good["attributes"], "transactions": {"h24": {"buys": huge, "sells": 5}}}}
        try:
            converted = geckoterminal._gt_pool_to_ds_pair(odd, "eth")
        except OverflowError:                              # what 0.7.2 and the first draft of 0.8.0 did
            pytest.fail("a count of 1e999 ended in OverflowError")
        assert converted is None or isinstance(converted, dict)


def test_a_pass_on_the_assumed_chain_is_no_verdict_in_the_json(monkeypatch) -> None:
    """For a token on a chain with no id here, honeypot.is is asked about Ethereum. A
    program reading `is_honeypot: false` there would take the token for cleared."""
    monkeypatch.setattr(scanner_runner, "fetch_dex_pairs", lambda a, c=None: found(pair(chain="pulsechain")))
    monkeypatch.setattr(scanner_runner, "fetch_honeypot", lambda a, cid: honeypot_ok())
    result, code = memecheck.run_token(EVM, as_json=True)
    metrics = result["sources"]["honeypot"]["metrics"]
    assert metrics["is_honeypot"] is None and metrics["asked_about"] == "ethereum" and code == 3
    trap = honeypot_ok(honeypotResult={"isHoneypot": True, "honeypotReason": "cannot sell"})
    monkeypatch.setattr(scanner_runner, "fetch_honeypot", lambda a, cid: trap)
    result, code = memecheck.run_token(EVM, as_json=True)
    assert result["sources"]["honeypot"]["metrics"]["is_honeypot"] is True and code == 2


# ----------------------------- sums as 0.7.2 added them ---------------------


def test_whole_numbers_are_added_exactly_however_large() -> None:
    """Found by the comparison with 0.7.2 on a second seed: two pools with buy counts of
    plus and minus 10**400. Python adds whole numbers exactly, so in 0.7.2 they cancelled,
    the real counts remained and the sell-pressure flag was raised. As floats they are
    infinity minus infinity, which is not a number, and the flag was lost."""
    from memecheck.common.format import as_float, raw_number, total

    from memecheck.common.format import exceeds

    huge = 10 ** 400
    assert total([huge, -huge, 0, 0, 400]) == 400
    assert total([huge, 400]) == huge + 400 and total([-huge]) == -huge     # whole numbers stay whole
    assert total([huge, 1.5]) == float("inf")                       # a float met it: 0.7.2 ended in a traceback there
    cancelled = total([huge, float("-inf")])
    assert cancelled != cancelled                                   # ... and the float still counts: infinity minus infinity
    assert total([1e308, 1e308]) == float("inf")
    mixed = total([float("inf"), float("-inf"), 5])
    assert mixed != mixed                                           # infinities of both signs: not a number, as it was
    assert total([]) == 0 and total([True, True, False]) == 2
    # floats are added by Python's own sum, as 0.7.2 added them: on Python 3.12 and later that is
    # with compensation, and these four pools come to just under $20,000
    four = [16738.42, 1815.08, 1149.1, 297.4]
    assert total(four) == sum(four)
    # comparisons on the figures as given
    assert exceeds(3 * 2 ** 52 + 1, 2 ** 53, 1.5) and not exceeds(3 * 2 ** 52, 2 ** 53, 1.5)
    assert exceeds(-huge, float("-inf"), 1.5) and not exceeds(float("-inf"), float("-inf"), 1.5)
    # a count too large to multiply by a float (0.7.2 ended in a traceback): worked out exactly
    assert exceeds(10 ** 401, huge, 1.5) and not exceeds(huge, huge, 1.5) and not exceeds(5, huge, 1.5)
    assert exceeds(3 * huge // 2 + 1, huge, 1.5) and not exceeds(3 * huge // 2, huge, 1.5)
    assert exceeds(float("inf"), huge, 1.5) and not exceeds(float("nan"), huge, 1.5)
    assert not exceeds(huge, huge, float("inf")) and exceeds(huge, -huge, float("inf"))
    assert [raw_number(x) for x in (7, True, False, 2.5, "3", "1e999", None, "x", float("nan"), [1])] == [
        7, 1, 0, 2.5, 3.0, float("inf"), None, None, None, None]
    assert isinstance(raw_number(huge), int) and as_float(huge) == float("inf") and as_float(-huge) == float("-inf")

    pools = [pair(txns={"h24": {"buys": huge, "sells": 0}}), pair(txns={"h24": {"buys": -huge, "sells": 0}}),
             pair(txns={"h24": {"buys": 0, "sells": 2000}}), pair(txns={"h24": {"buys": 400, "sells": 3}})]
    flags, notes, metrics = analyze_dexscreener(pools[0], pools)
    assert "Sells heavily outpacing buys — distribution underway." in flags
    assert (metrics["buys_24h"], metrics["sells_24h"]) == (400, 2003)
    assert not any("non-finite" in item for item in metrics["not_checked"])
    # the same for the dollar figures: plus and minus 10**400 of liquidity leave the real pools' total
    pools = [pair(liquidity={"usd": huge}), pair(liquidity={"usd": -huge}), pair(liquidity={"usd": 5_000})]
    flags, notes, metrics = analyze_dexscreener(pools[0], pools)
    assert metrics["liquidity_usd"] == 5_000.0 and any(flag.startswith("Thin liquidity ($5.00K)") for flag in flags)


@pytest.mark.parametrize("huge", [10 ** 400, "1e999", float("inf"), 1e15, 5e20])
def test_a_dollar_figure_beyond_any_market_is_not_a_check_that_ran(monkeypatch, huge) -> None:
    """A liquidity of 10**400 dollars makes a pool look bottomless: no thin-liquidity flag,
    no low ratio. 0.7.2 ended in a traceback on the whole number and called the token
    clean on the float. The comparisons still run on it; the scan is not called clean."""
    odd = pair(liquidity={"usd": huge})
    flags, notes, metrics = analyze_dexscreener(odd, [odd])
    assert "liquidity size (a figure reported is not one a market has)" in metrics["not_checked"]
    assert not any(flag.startswith("Thin liquidity") for flag in flags)
    result, code = scan(monkeypatch, SOL, found(odd), rug=rug_report())
    assert code != 0 and not result["complete"]
    for field, what in (("marketCap", "market cap"), ("volume", "24h volume")):
        odd = pair(**{field: ({"h24": huge} if field == "volume" else huge)})
        metrics = analyze_dexscreener(odd, [odd])[2]
        assert f"{what} (a figure reported is not one a market has)" in metrics["not_checked"], field
    # a large real market is not caught by it
    deep = pair(liquidity={"usd": 9.9e14}, marketCap=9.9e14, volume={"h24": 9.9e14})
    assert not any("not one a market has" in item for item in analyze_dexscreener(deep, [deep])[2]["not_checked"])


def test_every_figure_a_pool_reports_is_looked_at_not_only_the_totals(monkeypatch) -> None:
    """The four answers the fourth review found that were still called clean."""
    inf = float("inf")
    note = "liquidity size (a figure reported is not one a market has)"
    # plus and minus 1e999 in two pools: the total is not a number, and RugCheck's figure
    # settles "no pool reports a figure", but not that two of the figures are not real
    pools = [pair(liquidity={"usd": inf}), pair(liquidity={"usd": -inf})]
    result, code = scan(monkeypatch, SOL, found(*pools), rug=rug_report(totalMarketLiquidity=80_000.0))
    assert note in result["not_checked"] and code == 3
    # two figures beyond any market that add up to one that is not
    pools = [pair(liquidity={"usd": 2e15}), pair(liquidity={"usd": -1.5e15})]
    assert note in analyze_dexscreener(pools[0], pools)[2]["not_checked"]
    # a market cap that is fine next to a fully diluted value that is not
    odd = pair(marketCap=1_000_000.0, fdv=1e16)
    assert "market cap (a figure reported is not one a market has)" in analyze_dexscreener(odd, [odd])[2]["not_checked"]
    # the entries for a ratio nobody can work out
    odd = pair(liquidity={"usd": "1e999"}, marketCap="1e999", volume={"h24": "1e999"})
    entries = analyze_dexscreener(odd, [odd])[2]["not_checked"]
    assert "liquidity against market cap (indeterminate ratio)" in entries
    assert "trading volume against liquidity (indeterminate ratio)" in entries


@pytest.mark.parametrize("buys, sells, flagged", [
    (2 ** 53, 3 * 2 ** 52 + 1, True),               # one above 1.5 times the buys, and the same float as 1.5 times
    (2 ** 53, 3 * 2 ** 52, False),
    (float("-inf"), -(10 ** 400), True),            # minus a whole number of 401 digits is above minus infinity
])
def test_counts_are_compared_as_whole_numbers_when_they_are(buys, sells, flagged) -> None:
    odd = pair(txns={"h24": {"buys": buys, "sells": sells}})
    flags = analyze_dexscreener(odd, [odd])[0]
    assert ("Sells heavily outpacing buys — distribution underway." in flags) is flagged


def test_what_a_command_prints_as_json_is_json(monkeypatch, capsys) -> None:
    """A label copied from a source as it came (a token symbol that was the number
    infinity) used to be printed as `Infinity`, which no JSON parser has to accept."""
    from memecheck.common.format import json_safe

    assert json_safe({"a": float("inf"), "b": [float("nan"), 1.5, {"c": float("-inf")}], "d": "x", "e": 10 ** 400}) == {
        "a": None, "b": [None, 1.5, {"c": None}], "d": "x", "e": 10 ** 400}
    odd = pair(quoteToken={"symbol": float("inf")}, dexId=float("nan"), baseToken={"symbol": float("-inf")})
    monkeypatch.setattr(scanner_runner, "fetch_dex_pairs", lambda a, c=None: found(odd))
    monkeypatch.setattr(scanner_runner, "fetch_rugcheck", lambda a: rug_report(score_normalised=float("inf"), score=float("nan")))
    monkeypatch.setattr(cli, "run_token", scanner_runner.run_token)
    with pytest.raises(SystemExit):
        cli.main(["scan", SOL, "--json"])
    printed = capsys.readouterr().out
    assert "Infinity" not in printed and "NaN" not in printed
    payload = json.loads(printed, parse_constant=lambda name: pytest.fail(f"{name} in the output"))
    assert payload["sources"]["dexscreener"]["metrics"]["quote_symbol"] is None
    # ... and so is what the function hands back to a caller
    result, _code = scanner_runner.run_token(SOL, as_json=True)
    assert result["sources"]["dexscreener"]["metrics"]["quote_symbol"] is None
    json.dumps(result, allow_nan=False)


# ----------------------------- the fifth review -----------------------------


def nested(depth: int) -> list:
    """[[[...]]], `depth` lists deep, built without recursion."""
    inner: list = []
    for _ in range(depth - 1):
        inner = [inner]
    return inner


@pytest.mark.parametrize("depth", [70, 1_500, 20_000])
def test_a_label_nested_a_thousand_deep_does_not_end_the_scan(monkeypatch, capsys, depth) -> None:
    """A token symbol that is a list nested 1,500 deep ended `scan` in a RecursionError after
    its verdict was printed (exit 1 for a HONEYPOT) and `scan --json` before anything was."""
    from memecheck.common.format import json_safe

    deep = nested(depth)
    cleaned = json_safe({"label": deep, "figure": float("inf"), "kept": [1, [2, [3.5, float("nan")]]]})
    assert cleaned["figure"] is None and cleaned["kept"] == [1, [2, [3.5, None]]]
    json.dumps(cleaned, allow_nan=False)                # whatever comes out can be written, on any Python
    level, levels = cleaned["label"], 1
    while isinstance(level, list) and level:
        level, levels = level[0], levels + 1
    assert level == "(nested too deeply to show)" and levels == 64
    assert json_safe(nested(10)) == nested(10)          # what is not that deep is left as it is
    assert json_safe(float("nan")) is None and json_safe("x") == "x" and json_safe((1, float("inf"))) == [1, None]

    odd = pair(chain="ethereum", baseToken={"symbol": deep, "address": EVM})
    trap = {"honeypotResult": {"isHoneypot": True, "honeypotReason": "cannot sell"}, "simulationSuccess": True,
            "simulationResult": {"buyTax": 0, "sellTax": 0}, "contractCode": {"openSource": True}}
    monkeypatch.setattr(scanner_runner, "fetch_dex_pairs", lambda a, c=None: found(odd))
    monkeypatch.setattr(scanner_runner, "fetch_honeypot", lambda a, cid: trap)
    monkeypatch.setattr(cli, "run_token", scanner_runner.run_token)
    for argv in (["scan", EVM], ["scan", EVM, "--json"]):
        with pytest.raises(SystemExit) as stop:
            cli.main(argv)
        printed = capsys.readouterr().out
        assert stop.value.code == 2, argv               # the verdict's exit code, not a traceback's
        if "--json" in argv:
            assert json.loads(printed)["verdict"].startswith("HONEYPOT")
        else:
            assert "Verdict: HONEYPOT" in printed


def test_a_price_impact_beyond_any_figure_is_a_flag(monkeypatch) -> None:
    """A pool reporting a liquidity of 1e-310: buying anything moves the price by more than a
    float can say. 0.7.2 flagged it ("inf% above displayed"); dropping it as "not a figure"
    turned a HARD PASS that `prep` refused into a RISKY whose plan was printed."""
    tiny = pair(chain="ethereum", liquidity={"usd": 1e-310})
    flags, notes, metrics = scanner_runner._analyze_exit_liquidity(tiny, 1_000.0, 5.0, None)
    assert flags == ["Buying $1.00K here moves the price beyond any figure above displayed — this pool is too "
                     "thin for your intended size."]
    assert metrics["supported"] is True and "not_checked" not in metrics
    assert any("no upper limit" in note for note in notes)
    # ... also with the reserves given and the quote side next to nothing
    assert scanner_runner._analyze_exit_liquidity(
        pair(chain="ethereum", liquidity={"usd": 80_000.0, "base": 1e6, "quote": 1e-310}), 100.0, 5.0, None)[0]
    # an impact that is no figure at all is still listed as not checked, not flagged
    monkeypatch.setattr(scanner_runner, "round_trip_slippage", lambda *a, **k: {"price_impact_pct": float("nan")})
    assert scanner_runner._analyze_exit_liquidity(pair(chain="ethereum"), 100.0, 5.0, None)[0] == []


@pytest.mark.parametrize("zero", [0.0, 0, False, -0.0])
def test_a_pool_reporting_zero_does_not_turn_whole_numbers_into_floats(zero) -> None:
    """The fourth review's case with a second pool whose sells are `0.0`. 0.7.2's `x or 0`
    made every zero the whole number 0; as a float it turned the sum into one, and the
    flag (one sell over 1.5 times the buys) was lost in the rounding."""
    big = pair(txns={"h24": {"buys": 2 ** 53, "sells": 3 * 2 ** 52 + 1}})
    other = pair(txns={"h24": {"buys": 0, "sells": zero}})
    assert total([3 * 2 ** 52 + 1, zero]) == 3 * 2 ** 52 + 1 and isinstance(total([3 * 2 ** 52 + 1, zero]), int)
    assert "Sells heavily outpacing buys — distribution underway." in analyze_dexscreener(big, [big, other])[0]
    assert "Sells heavily outpacing buys — distribution underway." in analyze_dexscreener(big, [other, big])[0]


def test_the_ratios_are_worked_out_on_the_figures_as_given() -> None:
    """Whole numbers divide exactly. 34587645138205406 over 1152921504606846977 is just under
    0.03 (flag), and the floats of the two divide to 0.03 itself (no flag); the same for a
    volume of 50.00000000000001 times the liquidity."""
    from memecheck.common.format import ratio

    assert ratio(34587645138205406, 1152921504606846977) < 0.03 == float(34587645138205406) / float(1152921504606846977)
    assert ratio(450359962737049790, 9007199254740995) > 50.0 == float(450359962737049790) / float(9007199254740995)
    assert ratio(1, 0) is None and ratio(1.5, 0.0) is None and ratio(10 ** 400, 10 ** 399) == 10.0
    assert ratio(10 ** 400, 3) == float("inf") and ratio(10 ** 400, 2.0) == float("inf")
    undefined = ratio(float("inf"), float("inf"))
    assert undefined != undefined
    low = pair(liquidity={"usd": 34587645138205406}, marketCap=1152921504606846977, volume={"h24": 1})
    assert any(f.startswith("Liq/MC ratio 0.030 is very low") for f in analyze_dexscreener(low, [low])[0])
    churn = pair(liquidity={"usd": 9007199254740995}, volume={"h24": 450359962737049790}, marketCap=None, fdv=None)
    assert any(f.startswith("Volume is 50x liquidity") for f in analyze_dexscreener(churn, [churn])[0])
    # two pools: the sum is divided, and it is the whole number
    half = pair(liquidity={"usd": 17293822569102703}, marketCap=1152921504606846977, volume={"h24": 1})
    assert any(f.startswith("Liq/MC ratio 0.030 is very low") for f in analyze_dexscreener(half, [half, half])[0])


def test_a_count_too_large_for_a_float_does_not_cost_the_rest_of_the_market_data() -> None:
    odd = pair(txns={"h24": {"buys": 10 ** 400, "sells": 5}}, liquidity={"usd": 9_000.0})
    flags, _notes, metrics = analyze_dexscreener(odd, [odd])
    assert any(f.startswith("Thin liquidity ($9.00K)") for f in flags)
    assert not any("could not be read" in item for item in metrics["not_checked"])
    assert "buy/sell balance (non-finite transaction count)" in metrics["not_checked"]
    flipped = pair(txns={"h24": {"buys": 5, "sells": 10 ** 400}})
    assert "Sells heavily outpacing buys — distribution underway." in analyze_dexscreener(flipped, [flipped])[0]
