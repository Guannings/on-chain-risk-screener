"""`prep`, `plan`, `calc` and the journal: what changed in 0.8.0.

  * prep refuses when the scan found no pool, and warns (without calling the
    scan clean) when checks did not run;
  * a plain `prep` is a spot purchase: swap fees, no funding, no liquidation,
    never larger than the account;
  * every prep / cex-prep run that reaches a verdict is in the journal,
    refused and --json runs included;
  * input the planner cannot use ends in one line and exit 3, not a traceback;
  * `scan --check-deployer` says it is switched off and does not run the scoring.

The scan, the exchange ticker and the funding fetcher are replaced: no network.
"""

from __future__ import annotations

import argparse
import json

import pytest

from memecheck import cli
from memecheck.common import cex_health, deployer, geckoterminal, journal, jupiter, mmr_tiers, sources
from memecheck.common.position import (
    DEFAULT_FEE_BPS,
    DEFAULT_SPOT_FEE_BPS,
    asked_notional,
    compute_plan,
    format_plan,
    plan_to_dict,
)
from memecheck.common.verdict import make_verdict
from memecheck.scanner import runner as scanner_runner

ADDR = "0x1111111111111111111111111111111111111111"
REAL_RUN_TOKEN = scanner_runner.run_token       # fake_scan replaces the attribute; this is the function
CLEAN = make_verdict([], None)
RISKY = make_verdict(["a flag"], None)
HARD_PASS = make_verdict(["f"] * 4, None)
HONEYPOT = make_verdict([], {"is_honeypot": True})
NO_DATA = make_verdict([], None, ["market data"], market_data=False)
INCOMPLETE = make_verdict([], None, ["holder concentration", "LP lock"])
SCAN_EXIT = {CLEAN: 0, RISKY: 1, HARD_PASS: 1, HONEYPOT: 2, NO_DATA: 3, INCOMPLETE: 3}


def prep_args(**over) -> argparse.Namespace:
    base = dict(cmd="prep", address=ADDR, chain=None, account=1000.0, risk=1.0, entry=1.0,
                stop=0.9, leverage=None, symbol=None, funding=None, hold_hours=24.0,
                force=False, as_json=False)
    base.update(over)
    return argparse.Namespace(**base)


def fake_scan(monkeypatch, verdict: str, not_checked=(), pool_fee_bps=None, market_data=None):
    """Replace run_token. Returns the list its calls are recorded in."""
    calls: list[dict] = []
    if market_data is None:
        market_data = not verdict.startswith("NO DATA")

    def run_token(addr, forced_chain=None, as_json=False, buy_size_usd=None,
                  max_slippage_pct=5.0, fee_bps_override=None):
        calls.append({"addr": addr, "chain": forced_chain, "buy_size_usd": buy_size_usd})
        sources = {}
        if pool_fee_bps is not None:
            sources["exit_simulator"] = {"metrics": {"supported": True, "fee_bps": pool_fee_bps}}
        result = {"address": addr, "verdict": verdict, "sources": sources, "flags": [],
                  "not_checked": list(not_checked), "complete": not not_checked,
                  "market_data": market_data}
        return result, SCAN_EXIT[verdict]

    monkeypatch.setattr(scanner_runner, "run_token", run_token)
    return calls


def rows():
    return journal.list_entries(limit=50)


@pytest.fixture(autouse=True)
def kraken_schedule_not_reachable(monkeypatch):
    """Plans for Kraken read its margin schedule live. Here that read finds nothing,
    so the built-in copy is used; tests/test_margin_schedule.py covers the live path."""
    monkeypatch.setattr(mmr_tiers, "fetch_kraken_schedule", lambda symbol: None)


# ----------------------------- the gate ------------------------------------


def test_no_pool_found_refuses_the_plan(monkeypatch, capsys) -> None:
    fake_scan(monkeypatch, NO_DATA, ["market data — nothing found", "contract — chain unknown"])
    code = cli._run_prep(prep_args())
    out = capsys.readouterr().out
    assert code == 3                      # refused, and the reason is "could not tell"
    assert "REFUSING TO PRINT PLAN" in out and "NO DATA" in out
    assert "TRADE PLAN" not in out and "Scan clean" not in out
    (row,) = rows()
    assert (row.refused, row.forced, row.venue) == (True, False, "dex")
    assert row.verdict == NO_DATA and row.notes == "2 check(s) did not run"


def test_force_prints_the_plan_for_a_no_data_scan_and_records_it(monkeypatch, capsys) -> None:
    fake_scan(monkeypatch, NO_DATA, ["market data — nothing found"])
    code = cli._run_prep(prep_args(force=True))
    out = capsys.readouterr().out
    assert code == 3 and "under protest" in out and "TRADE PLAN" in out
    (row,) = rows()
    assert (row.refused, row.forced) == (False, True)


def test_an_incomplete_scan_is_never_called_clean(monkeypatch, capsys) -> None:
    fake_scan(monkeypatch, INCOMPLETE, ["holder concentration", "LP lock"])
    code = cli._run_prep(prep_args())
    out = capsys.readouterr().out
    assert code == 3
    assert "Scan INCOMPLETE — this is not a clean scan." in out
    assert "2 checks did not run (listed above)." in out
    assert "Scan clean" not in out and "REFUSING" not in out
    assert "TRADE PLAN" in out            # printed, with the warning in front of it
    (row,) = rows()
    assert (row.refused, row.forced, row.verdict) == (False, False, INCOMPLETE)


def test_a_risky_scan_with_open_checks_says_so(monkeypatch, capsys) -> None:
    fake_scan(monkeypatch, RISKY, ["LP lock"])
    code = cli._run_prep(prep_args())
    out = capsys.readouterr().out
    assert code == 1 and "Scan returned RISKY." in out
    assert "1 check did not run (listed above)." in out
    fake_scan(monkeypatch, RISKY)
    cli._run_prep(prep_args())
    assert "did not run" not in capsys.readouterr().out


def test_a_clean_scan_says_every_check_ran(monkeypatch, capsys) -> None:
    fake_scan(monkeypatch, CLEAN)
    code = cli._run_prep(prep_args())
    out = capsys.readouterr().out
    assert code == 0 and "Scan clean — every check ran, no automatic red flags." in out


@pytest.mark.parametrize("verdict, code, reason", [
    (HONEYPOT, 2, "HONEYPOT"), (HARD_PASS, 2, "HARD PASS"), (NO_DATA, 3, "NO DATA"),
])
def test_refusals_are_journalled_in_text_and_in_json(monkeypatch, capsys, verdict, code, reason) -> None:
    fake_scan(monkeypatch, verdict)
    assert cli._run_prep(prep_args()) == code
    capsys.readouterr()
    assert cli._run_prep(prep_args(as_json=True)) == code
    payload = json.loads(capsys.readouterr().out)
    assert payload["gate"] == {"refused": True, "reason": reason, "force": False,
                               "no_pool": verdict == NO_DATA, "not_checked": []}
    assert "plan" not in payload
    assert [(r.refused, r.verdict) for r in rows()] == [(True, verdict), (True, verdict)]


def test_json_runs_that_print_a_plan_are_journalled_too(monkeypatch, capsys) -> None:
    fake_scan(monkeypatch, INCOMPLETE, ["LP lock"])
    assert cli._run_prep(prep_args(as_json=True)) == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["gate"]["reason"] == "INCOMPLETE (printed with warning)"
    assert payload["gate"]["not_checked"] == ["LP lock"] and payload["plan"]["spot"] is True
    assert len(rows()) == 1


# ----------------------------- the spot plan --------------------------------


def test_a_plain_prep_is_costed_as_a_spot_purchase(monkeypatch, capsys) -> None:
    calls = fake_scan(monkeypatch, CLEAN, pool_fee_bps=100)       # a 1% pool
    code = cli._run_prep(prep_args(account=1000.0, risk=1.0, entry=1.0, stop=0.9))
    out = capsys.readouterr().out
    notional = 1000.0 * 0.01 / 0.10                               # risk / stop distance
    assert calls == [{"addr": ADDR, "chain": None, "buy_size_usd": pytest.approx(notional)}]
    assert code == 0
    assert "BUY (spot, no leverage)" in out and "NO LEVERAGE" in out
    assert "Liquidation price" not in out and "Funding (" not in out and "MMR used" not in out
    fee = notional * 200 / 10_000                                 # the pool's 1%, in and out
    assert f"Swap fees, in + out: ${fee:,.2f}   (200 bps of the position; the DEX's usual fee, twice)" in out
    assert "A stop on a DEX is not an order." in out
    (row,) = rows()
    assert row.leverage == 1.0 and row.funding_per_8h_pct is None
    assert row.position_notional_usd == pytest.approx(notional)


def test_the_spot_fee_default_is_used_when_the_pool_fee_is_unknown(monkeypatch, capsys) -> None:
    fake_scan(monkeypatch, CLEAN)                                  # no exit-simulator block
    cli._run_prep(prep_args(as_json=True))
    plan = json.loads(capsys.readouterr().out)["plan"]
    assert plan["inputs"]["fee_bps"] == DEFAULT_SPOT_FEE_BPS == 60
    assert plan["costs"]["estimated_funding_usd"] == 0.0 and plan["spot"] is True


@pytest.mark.parametrize("extra", [{"leverage": 3.0}, {"funding": 0.02}, {"symbol": "XRP"}])
def test_leverage_funding_or_a_perp_symbol_make_it_a_leveraged_plan(monkeypatch, capsys, extra) -> None:
    fake_scan(monkeypatch, CLEAN, pool_fee_bps=100)
    monkeypatch.setattr(
        cli, "_resolve_funding",
        lambda funding, symbol: (funding if funding is not None else 0.01, None, None, {}),
    )
    cli._run_prep(prep_args(as_json=True, **extra))
    plan = json.loads(capsys.readouterr().out)["plan"]
    assert plan["spot"] is False and plan["inputs"]["fee_bps"] == DEFAULT_FEE_BPS
    assert plan["liquidation"]["price"] > 0


@pytest.mark.parametrize("verdict, code, says", [
    (HONEYPOT, 2, "The scan above says a HONEYPOT."),
    (HARD_PASS, 2, "The scan above says HARD PASS."),
    (NO_DATA, 3, "The scan above says no pool for this address (NO DATA)."),
    (RISKY, 1, None),
    (INCOMPLETE, 3, None),
    (CLEAN, 3, None),
])
def test_a_spot_position_larger_than_the_account_is_still_scanned(monkeypatch, capsys, verdict, code, says) -> None:
    """A stop tighter than the risk percentage asks for a spot purchase larger than the
    account, so no plan can be made. 0.7.2 scanned before it planned and said HONEYPOT,
    exit 2, for such a run. The scan still runs: the verdict is not lost behind "no plan"."""
    calls = fake_scan(monkeypatch, verdict)
    got = cli._run_prep(prep_args(account=1000.0, risk=1.0, entry=1.0, stop=0.999))
    out = capsys.readouterr().out
    # the purchase is simulated at the size asked for, which is the size 0.7.2 planned
    size = asked_notional(1000.0, 1.0, 1.0, 0.999)
    assert size == pytest.approx(10_000.0)
    assert got == code and calls == [{"addr": ADDR, "chain": None, "buy_size_usd": size}]
    assert "⛔ NO PLAN" in out and "TRADE PLAN" not in out
    assert "risking 1% with a stop 0.10% away needs a position of $10,000.00, more than the $1,000.00 account." in out
    assert (says in out) if says else ("The scan above says" not in out)
    (row,) = rows()
    assert (row.refused, row.forced, row.verdict, row.side) == (True, False, verdict, "long")
    # the same in JSON
    assert cli._run_prep(prep_args(account=1000.0, risk=1.0, entry=1.0, stop=0.999, as_json=True)) == code
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == verdict and "plan" not in payload
    assert payload["gate"]["refused"] is True and payload["gate"]["no_plan"].startswith("risking 1% with a stop 0.10% away")
    assert payload["gate"]["no_pool"] is (verdict == NO_DATA)


@pytest.mark.parametrize("numbers, why, size", [
    # 0.7.2 planned a short for this one, scanned, and said HONEYPOT
    (dict(entry=1.0, stop=1.05), "a stop above the entry describes a short", asked_notional(1000.0, 1.0, 1.0, 1.05)),
    (dict(leverage=-3.0), "leverage must be above zero", asked_notional(1000.0, 1.0, 1.0, 0.9)),
    (dict(entry=float("inf")), "entry_price must be a finite number", "nan"),
    (dict(account=1e308, risk=100.0, entry=100.0, stop=99.0, leverage=5.0), "beyond what can be planned", float("inf")),
    # ... and these 0.7.2 ended in a traceback on
    (dict(entry=1.0, stop=1.0), "entry_price and stop_price cannot be equal", "nan"),      # no size at all
    (dict(account=-5.0), "account_usd must be positive", asked_notional(-5.0, 1.0, 1.0, 0.9)),
    (dict(risk=0.0), "risk_pct must be in (0, 100]", 0.0),
])
def test_whatever_the_numbers_are_the_token_is_scanned(monkeypatch, capsys, numbers, why, size) -> None:
    """The fourth review, case 4a: with a stop above the entry `prep` ended in one line
    before the scan, and a honeypot went unreported. Numbers no plan can be made of
    are a reason to print no plan, not a reason to skip the scan."""
    calls = fake_scan(monkeypatch, HONEYPOT)
    assert cli._run_prep(prep_args(**numbers)) == 2
    captured = capsys.readouterr()
    assert captured.err == "" and "⛔ NO PLAN" in captured.out and "TRADE PLAN" not in captured.out
    assert "The scan above says a HONEYPOT." in captured.out and why in captured.out
    (call,) = calls
    if size == "nan":
        assert call["buy_size_usd"] != call["buy_size_usd"]
    else:
        assert call["buy_size_usd"] == size
    (row,) = rows()
    assert (row.refused, row.forced, row.verdict, row.position_notional_usd) == (True, False, HONEYPOT, 0.0)
    assert row.notes.startswith("no plan: ") and why in row.notes
    # the same in JSON, and it is JSON whatever the numbers were
    assert cli._run_prep(prep_args(as_json=True, **numbers)) == 2
    printed = capsys.readouterr().out
    assert "NaN" not in printed and "Infinity" not in printed
    payload = json.loads(printed)
    assert payload["verdict"] == HONEYPOT and "plan" not in payload and why in payload["gate"]["no_plan"]


def answers(monkeypatch, table) -> None:
    """What the sources answer, by a part of the address asked. The real scan runs on it."""
    def get_json(url, timeout=15):
        for part, answer in table:
            if part in url:
                return answer
        return {"_error": "HTTP 404 for " + url}

    for module in (sources, geckoterminal, jupiter):
        monkeypatch.setattr(module, "get_json", get_json)


def test_with_no_plan_the_purchase_is_simulated_all_the_same(monkeypatch, capsys) -> None:
    """The fourth review, case 4b: a stop 0.1% away on a thin pool one hour old with five
    sells to a buy. 0.7.2 simulated the $10,000 purchase, which made the fourth flag: HARD
    PASS, exit 2. Scanned without a purchase size the same token was RISKY, exit 1."""
    import time

    young = {"chainId": "ethereum", "dexId": "uniswap", "pairAddress": "0xpool",
             "baseToken": {"symbol": "TOK", "address": ADDR}, "quoteToken": {"symbol": "Q", "address": "0xquote"},
             "priceUsd": "0.5", "priceNative": "0.0033", "liquidity": {"usd": 15_000.0},
             "volume": {"h24": 7_500.0}, "txns": {"h24": {"buys": 400, "sells": 2000}},
             "marketCap": 150_000.0, "fdv": 150_000.0, "pairCreatedAt": int(time.time() * 1000) - 3_600_000}
    not_a_trap = {"honeypotResult": {"isHoneypot": False}, "simulationSuccess": True,
                  "simulationResult": {"buyTax": 0, "sellTax": 0}, "contractCode": {"openSource": True}, "flags": []}
    answers(monkeypatch, [("dexscreener.com/latest/dex/tokens", {"pairs": [young]}), ("honeypot.is", not_a_trap)])
    assert cli._run_prep(prep_args(account=1000.0, risk=1.0, entry=1.0, stop=0.999)) == 2
    out = capsys.readouterr().out
    assert "Buying $10.00K here moves the price" in out and "Verdict: HARD PASS" in out
    assert "⛔ NO PLAN" in out and "The scan above says HARD PASS." in out
    # without the purchase it is three flags, which is what a plain scan of the token says
    result, code = scanner_runner.run_token(ADDR)
    capsys.readouterr()
    assert code == 1 and len(result["flags"]) == 3 and result["verdict"].startswith("RISKY")


def test_spot_plan_arithmetic() -> None:
    plan = compute_plan(account_usd=2000.0, risk_pct=2.0, entry_price=0.5, stop_price=0.4,
                        fee_bps=50, spot=True)
    risk = 2000.0 * 0.02
    notional = risk / (0.1 / 0.5)
    assert plan.position_notional_usd == pytest.approx(notional) and notional <= 2000.0
    assert (plan.leverage_used, plan.margin_required_usd) == (1.0, pytest.approx(notional))
    assert plan.round_trip_fee_usd == pytest.approx(notional * 0.005)
    assert plan.estimated_funding_usd == 0.0 and plan.funding_pct_8h == 0.0
    assert (plan.safety_level, plan.safety_message, plan.margin_message) == ("ok", None, None)
    assert plan.maint_margin == 0.0 and plan.liquidation_price == 0.0
    one_r = plan.tp_scenarios[0]
    assert one_r.price == pytest.approx(0.6)
    assert one_r.net_pnl_usd == pytest.approx(risk - notional * 0.005)
    # exactly the whole account is still a spot purchase
    whole = compute_plan(account_usd=1000.0, risk_pct=10.0, entry_price=1.0, stop_price=0.9, spot=True)
    assert whole.position_notional_usd == pytest.approx(1000.0)


@pytest.mark.parametrize("kwargs, words", [
    (dict(entry_price=1.0, stop_price=1.1), "cannot be short"),
    (dict(entry_price=1.0, stop_price=0.9, leverage=2.0), "has no leverage"),
    (dict(entry_price=1.0, stop_price=0.99), "cannot be larger than the account"),
])
def test_what_a_spot_plan_refuses(kwargs, words) -> None:
    with pytest.raises(ValueError, match=words):
        compute_plan(account_usd=1000.0, risk_pct=5.0, spot=True, **kwargs)


# ----------------------------- the leveraged plan ---------------------------


def test_margin_the_account_does_not_hold_is_a_danger() -> None:
    plan = compute_plan(account_usd=1000.0, risk_pct=5.0, entry_price=1.0, stop_price=0.99, leverage=2.0)
    notional = 1000.0 * 0.05 / 0.01
    assert plan.margin_required_usd == pytest.approx(notional / 2) and notional / 2 > 1000.0
    assert plan.safety_level == "danger"
    assert plan.margin_message.startswith("DANGER: the position needs $2,500.00 of margin at 2x")
    text = format_plan(plan)
    assert "⛔ DANGER: the position needs $2,500.00" in text
    assert plan_to_dict(plan)["size"]["margin_message"] == plan.margin_message
    # the same trade with enough leverage, and with the leverage left to the planner, fits
    assert compute_plan(account_usd=1000.0, risk_pct=5.0, entry_price=1.0, stop_price=0.99,
                        leverage=5.0).margin_message is None
    auto = compute_plan(account_usd=1000.0, risk_pct=5.0, entry_price=1.0, stop_price=0.99)
    assert auto.margin_required_usd == pytest.approx(1000.0) and auto.margin_message is None


def test_a_short_target_at_or_below_zero_has_no_price() -> None:
    plan = compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=1.0, stop_price=1.6)
    prices = [s.price for s in plan.tp_scenarios]
    assert prices == [pytest.approx(0.4), None, None]       # 1 - 0.6, 1 - 1.2, 1 - 1.8
    text = format_plan(plan)
    assert text.count("not reachable: the price would have to fall to zero or below") == 2
    assert "exit $-" not in text and "exit $0" not in text.replace("exit $0.4", "")
    reachable = [s["reachable"] for s in plan_to_dict(plan)["tp_scenarios"]]
    assert reachable == [True, False, False]
    # the boundary: a target of exactly zero is not a price either
    assert compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=1.0, stop_price=2.0,
                        tp_r_multiples=[1.0]).tp_scenarios[0].price is None


def test_the_reminder_does_not_deny_the_tier_it_used() -> None:
    plain = format_plan(compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=1.0, stop_price=0.95))
    assert "tiered maintenance margin on large positions." in plain
    kraken = format_plan(compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=1.0,
                                      stop_price=0.95, venue="kraken-futures", symbol="BTC"))
    assert "kraken-futures default schedule as copied" in kraken and "tiered maintenance margin" not in kraken
    # a placeholder table is not the venue's schedule, so the reminder stays
    bybit = format_plan(compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=1.0,
                                     stop_price=0.95, venue="bybit", symbol="BTC"))
    assert "NOT the venue's schedule" in bybit and "tiered maintenance margin on large positions." in bybit


# ----------------------------- input errors ---------------------------------


def run_main(argv) -> int:
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    return int(stop.value.code or 0)


@pytest.mark.parametrize("argv, words", [
    (["plan", "--account", "1000", "--entry", "1", "--stop", "1"], "plan: entry_price and stop_price cannot be equal"),
    (["plan", "--account", "0", "--entry", "1", "--stop", "0.9"], "plan: account_usd must be positive"),
    (["plan", "--account", "1000", "--entry", "1", "--stop", "0.9", "--risk", "150"], "plan: risk_pct must be in (0, 100]"),
    (["calc", "--liq", "1", "--lev", "0"], "calc: --lev (the leverage) has to be above zero"),
    (["calc", "--liq", "0", "--lev", "5"], "calc: --liq (the entry price) has to be above zero"),
    (["--liq", "1", "--lev", "-2"], "calc: --lev (the leverage) has to be above zero"),
])
def test_unusable_input_is_one_line_and_exit_3(capsys, argv, words) -> None:
    assert run_main(argv) == 3
    captured = capsys.readouterr()
    assert captured.err.strip() == words and captured.out == ""


def test_calc_still_works(capsys) -> None:
    assert run_main(["calc", "--liq", "100", "--lev", "5", "--json"]) == 0
    sides = json.loads(capsys.readouterr().out)["sides"]
    assert sides["long"]["liq_price"] == pytest.approx(100 * (1 - 1 / 5 + 0.005))
    assert sides["short"]["liq_price"] == pytest.approx(100 * (1 + 1 / 5 - 0.005))


def test_scan_with_a_zero_leverage_extra_scans_and_says_so(monkeypatch, capsys) -> None:
    fake = lambda addr, **kw: ({"verdict": CLEAN, "flags": [], "sources": {}}, 0)  # noqa: E731
    monkeypatch.setattr(cli, "run_token", fake)
    assert run_main(["scan", ADDR, "--liq", "1", "--lev", "0"]) == 3            # scanned, and not a clean exit
    captured = capsys.readouterr()
    assert "scan: --lev (the leverage) has to be above zero (the scan ran without it)" in captured.err
    assert "LIQUIDATION MATH" not in captured.out


# ----------------------------- cex-prep -------------------------------------


def cex_args(**over) -> argparse.Namespace:
    base = dict(cmd="cex-prep", symbol="xrp", account=1000.0, risk=1.0, entry=1.0, stop=0.95,
                leverage=None, hold_hours=24.0, force=False, as_json=False)
    base.update(over)
    return argparse.Namespace(**base)


def fake_exchange(monkeypatch, verdict: str) -> None:
    monkeypatch.setattr(cex_health, "fetch_cex_ticker", lambda symbol: {"symbol": "PF_XRPUSD"})
    monkeypatch.setattr(
        cex_health, "analyze_cex_perp",
        lambda ticker, side=None: ([], ["a note"], {"funding_per_8h_pct": 0.01, "not_checked": []}),
    )
    monkeypatch.setattr(cex_health, "make_cex_verdict", lambda flags, not_checked=None: verdict)


def test_a_refused_cex_prep_is_in_the_journal(monkeypatch, capsys) -> None:
    fake_exchange(monkeypatch, "HARD PASS")
    assert cli._run_cex_prep(cex_args()) == 2
    assert "REFUSING TO PRINT PLAN" in capsys.readouterr().out
    assert cli._run_cex_prep(cex_args(as_json=True)) == 2
    assert json.loads(capsys.readouterr().out)["gate"]["refused"] is True
    assert cli._run_cex_prep(cex_args(force=True)) >= 1
    assert "TRADE PLAN" in capsys.readouterr().out
    recorded = [(r.venue, r.symbol_or_addr, r.refused, r.forced) for r in reversed(rows())]
    assert recorded == [("cex", "XRP", True, False), ("cex", "XRP", True, False), ("cex", "XRP", False, True)]


@pytest.mark.parametrize("verdict, code", [
    ("HARD PASS (4 flags)", 2), ("RISKY — proceed only with money already written off", 1),
    ("INCOMPLETE — 1 check did not run", 3), ("clean", 3),
])
def test_cex_prep_reports_the_screen_also_when_no_plan_can_be_made(monkeypatch, capsys, verdict, code) -> None:
    """0.7.2 planned with any number it was given and then reported the screen, HARD PASS
    as exit 2. Ending in one line because of the numbers lost that verdict."""
    fake_exchange(monkeypatch, verdict)
    assert cli._run_cex_prep(cex_args(leverage=-3.0)) == code
    captured = capsys.readouterr()
    assert captured.err == "" and f"Verdict: {verdict}" in captured.out and "a note" in captured.out
    assert "⛔ NO PLAN" in captured.out and "leverage must be above zero" in captured.out
    assert "TRADE PLAN" not in captured.out
    assert ("The screen above says HARD PASS." in captured.out) is (code == 2)
    (row,) = rows()
    assert (row.venue, row.refused, row.forced, row.verdict) == ("cex", True, False, verdict)
    assert row.notes.startswith("no plan: leverage must be above zero")
    # the same in JSON
    assert cli._run_cex_prep(cex_args(leverage=-3.0, as_json=True)) == code
    payload = json.loads(capsys.readouterr().out)
    assert payload["cex_check"]["verdict"] == verdict and "plan" not in payload
    assert payload["gate"]["refused"] is True and payload["gate"]["no_plan"].startswith("leverage must be above zero")
    assert payload["gate"]["reason"] == ("HARD PASS" if code == 2 else "no plan could be made")


# ----------------------------- the deployer option --------------------------


def test_check_deployer_says_it_is_off_and_runs_nothing(monkeypatch, capsys) -> None:
    def must_not_run(*args, **kwargs):
        raise AssertionError("the deployer scoring ran")

    monkeypatch.setattr(deployer, "score_deployer", must_not_run)
    result = {"verdict": RISKY, "flags": ["a flag"], "sources": {}, "chain": "solana"}
    monkeypatch.setattr(cli, "run_token", lambda addr, **kw: (dict(result), 1))
    sol = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
    assert run_main(["scan", sol, "--check-deployer"]) == 1          # the scan's own exit code
    out = capsys.readouterr().out
    assert "--check-deployer: switched off in this version." in out
    assert "isn't on Solana" not in out       # what 0.7.2 printed for every token, Solana ones too
    assert run_main(["scan", sol, "--check-deployer", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["deployer_history"] == {"skipped": True, "reason": cli._DEPLOYER_OFF}


def test_the_deployer_is_not_named_when_the_first_transaction_was_not_reached(monkeypatch) -> None:
    full_page = [{"signature": f"S{i}"} for i in range(deployer._PAGE_LIMIT)]
    pages = {"served": 0}

    def always_more(addr, limit=1000, before=None):
        pages["served"] += 1
        return full_page

    monkeypatch.setattr(deployer, "get_signatures_for_address", always_more)
    monkeypatch.setattr(
        deployer, "get_transaction",
        lambda sig: {"transaction": {"message": {"accountKeys": ["SOME_TRADER", "X"]}}},
    )
    # Up to 0.7.2 this returned "SOME_TRADER": the fee payer of the oldest trade in reach.
    assert deployer.find_deployer("BUSY_MINT") is None
    assert pages["served"] == deployer._MAX_DEPLOYER_PAGES
    report = deployer.score_deployer("BUSY_MINT")
    assert report.deployer is None and report.flag is None and "Could not resolve deployer" in report.note


def test_a_history_that_ends_on_a_page_boundary_is_still_the_whole_history(monkeypatch) -> None:
    full_page = [{"signature": f"S{i}"} for i in range(deployer._PAGE_LIMIT)]
    served = iter([full_page, []])
    monkeypatch.setattr(deployer, "get_signatures_for_address", lambda a, limit=1000, before=None: next(served))
    monkeypatch.setattr(
        deployer, "get_transaction",
        lambda sig: {"transaction": {"message": {"accountKeys": ["THE_DEPLOYER", "MINT"]}}} if sig == "S999" else None,
    )
    assert deployer.find_deployer("MINT") == "THE_DEPLOYER"


def test_an_rpc_failure_part_way_names_nobody(monkeypatch) -> None:
    full_page = [{"signature": f"S{i}"} for i in range(deployer._PAGE_LIMIT)]
    state = {"n": 0}

    def flaky(addr, limit=1000, before=None):
        state["n"] += 1
        if state["n"] == 2:
            raise deployer.SolanaRPCError("HTTP 429")
        return full_page

    monkeypatch.setattr(deployer, "get_signatures_for_address", flaky)
    monkeypatch.setattr(
        deployer, "get_transaction",
        lambda sig: {"transaction": {"message": {"accountKeys": ["SOME_TRADER"]}}},
    )
    assert deployer.find_deployer("MINT") is None


# ----------------------------- no pool, whatever the verdict ----------------


def real_scan_of_a_mint_without_a_pool(monkeypatch, **report):
    """The real run_token on a Solana mint that no source lists a pool for."""
    from tests.test_fail_closed import rug_report

    monkeypatch.setattr(scanner_runner, "fetch_dex_pairs", lambda a, c=None: (None, [], "No DEX pairs found"))
    monkeypatch.setattr(scanner_runner, "fetch_rugcheck", lambda mint: rug_report(**report))
    return "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"


def test_no_pool_refuses_the_plan_when_the_scan_also_raised_flags(monkeypatch, capsys) -> None:
    """A token nobody lists a pool for, with a live mint authority: the scan says RISKY
    (one flag). There is still nothing to buy into. Before this was fixed the plan was
    refused with no flags and printed with one to three, so more flags meant less refusal."""
    held = {"mintAuthority": "Auth", "token": {"mintAuthority": "Auth", "freezeAuthority": None}}
    mint = real_scan_of_a_mint_without_a_pool(monkeypatch, **held)
    code = cli._run_prep(prep_args(address=mint, entry=0.001, stop=0.0009))
    out = capsys.readouterr().out
    assert "Verdict: RISKY" in out and "No DEX pairs found" in out
    assert "REFUSING TO PRINT PLAN" in out and "scan found no pool for this address (NO DATA)" in out
    assert "TRADE PLAN" not in out and "Scan returned RISKY." not in out
    assert code == 2
    (row,) = rows()
    assert (row.refused, row.forced) == (True, False) and row.verdict.startswith("RISKY")
    assert cli._run_prep(prep_args(address=mint, entry=0.001, stop=0.0009, as_json=True)) == 2
    gate = json.loads(capsys.readouterr().out)["gate"]
    assert (gate["refused"], gate["reason"], gate["no_pool"]) == (True, "NO DATA", True)


def test_the_same_token_without_a_flag_and_with_force(monkeypatch, capsys) -> None:
    mint = real_scan_of_a_mint_without_a_pool(monkeypatch)
    assert cli._run_prep(prep_args(address=mint, entry=0.001, stop=0.0009)) == 3       # NO DATA
    assert "REFUSING TO PRINT PLAN" in capsys.readouterr().out
    held = {"mintAuthority": "Auth", "token": {"mintAuthority": "Auth", "freezeAuthority": None}}
    mint = real_scan_of_a_mint_without_a_pool(monkeypatch, **held)
    code = cli._run_prep(prep_args(address=mint, entry=0.001, stop=0.0009, force=True))
    out = capsys.readouterr().out
    assert "No pool was found for this address." in out and "under protest" in out and "TRADE PLAN" in out
    assert "Scan returned RISKY." not in out and code == 1
    assert [(r.refused, r.forced) for r in rows()] == [(False, True), (True, False)]


@pytest.mark.parametrize("scan_exit, level, refuse, expected", [
    (0, "ok", False, 0), (0, "warn", False, 1), (0, "danger", False, 2),
    (1, "ok", False, 1), (1, "danger", False, 2), (2, "ok", False, 2),
    (3, "ok", False, 3),          # incomplete and nothing worse known
    (3, "warn", False, 1),        # an incomplete screen must not hide the plan's warning
    (3, "danger", False, 2),      # nor its DANGER
    (1, "ok", True, 2), (2, "ok", True, 2), (0, "danger", True, 2),
    (3, "ok", True, 3),           # refused because nothing at all was found
])
def test_one_exit_code_for_screen_and_plan(scan_exit, level, refuse, expected) -> None:
    plan = argparse.Namespace(safety_level=level)
    assert cli._combined_exit_code(scan_exit, plan, refuse) == expected


# ----------------------------- option values the scan cannot use ------------


@pytest.mark.parametrize("extra, words", [
    (["--buy-size", "-100"], "scan: --buy-size has to be a dollar amount above zero"),
    (["--buy-size", "0"], "scan: --buy-size has to be a dollar amount above zero"),
    (["--buy-size", "nan"], "scan: --buy-size has to be a dollar amount above zero"),
    (["--max-slippage", "0"], "scan: --max-slippage has to be a percentage above zero"),
    (["--max-slippage", "inf"], "scan: --max-slippage has to be a percentage above zero"),
    (["--fee-bps", "20000"], "scan: --fee-bps has to be between 0 and 9999 (basis points)"),
    (["--fee-bps", "-1"], "scan: --fee-bps has to be between 0 and 9999 (basis points)"),
    (["--liq", "1"], "scan: --liq and --lev go together (the entry price and the leverage)"),
    (["--lev", "5"], "scan: --liq and --lev go together (the entry price and the leverage)"),
    (["--json", "--liq", "0", "--lev", "5"], "scan: --liq (the entry price) has to be above zero"),
    (["--liq", "1", "--lev", "nan"], "scan: --lev (the leverage) has to be above zero"),
])
def test_an_option_the_scan_cannot_use_does_not_stop_the_scan(monkeypatch, capsys, extra, words) -> None:
    """The fifth review: `scan <honeypot> --buy-size 0` ended in one line, exit 3, before any
    request. 0.7.2 scanned whatever stood next to the address and said HONEYPOT, exit 2."""
    asked = []

    def fake(addr, **kw):
        asked.append(kw)
        return {"verdict": HONEYPOT, "flags": ["HONEYPOT"], "sources": {}}, 2

    monkeypatch.setattr(cli, "run_token", fake)
    assert run_main(["scan", ADDR] + extra) == 2
    captured = capsys.readouterr()
    assert captured.err.strip() == words + " (the scan ran without it)" and len(asked) == 1
    assert "LIQUIDATION MATH" not in captured.out
    # the flags have thresholds of their own; an unusable --max-slippage only loses its own line
    assert asked[0]["max_slippage_pct"] == (5.0 if "--max-slippage" in extra else 5.0)
    if "--json" in extra:
        payload = json.loads(captured.out)
        assert payload["options_not_used"] == [words[len("scan: "):]] and "liquidation" not in payload


@pytest.mark.parametrize("scan_exit, expected", [(0, 3), (1, 1), (2, 2), (3, 3)])
def test_with_an_option_it_could_not_use_the_scan_never_exits_clean(monkeypatch, capsys, scan_exit, expected) -> None:
    monkeypatch.setattr(cli, "run_token", lambda addr, **kw: ({"verdict": "x", "flags": [], "sources": {}}, scan_exit))
    assert run_main(["scan", ADDR, "--buy-size", "0", "--fee-bps", "-1"]) == expected
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2 and all(line.endswith("(the scan ran without it)") for line in err)


def test_a_buy_size_the_scan_cannot_use_is_listed_as_not_checked(monkeypatch, capsys) -> None:
    """End to end on the real scan: the price impact asked for is under NOT CHECKED, the verdict
    is the token's, and the exit code is not 0."""
    deep = {"chainId": "ethereum", "dexId": "uniswap", "pairAddress": "0xpool",
            "baseToken": {"symbol": "TOK", "address": ADDR}, "quoteToken": {"symbol": "Q", "address": "0xquote"},
            "priceUsd": "0.5", "priceNative": "0.0033", "liquidity": {"usd": 5_000_000.0},
            "volume": {"h24": 2_500_000.0}, "txns": {"h24": {"buys": 500, "sells": 480}},
            "marketCap": 50_000_000.0, "fdv": 50_000_000.0, "pairCreatedAt": 1_000_000_000_000}
    trap = {"honeypotResult": {"isHoneypot": True, "honeypotReason": "cannot sell"}, "simulationSuccess": True,
            "simulationResult": {"buyTax": 0, "sellTax": 0}, "contractCode": {"openSource": True}, "flags": []}
    answers(monkeypatch, [("dexscreener.com/latest/dex/tokens", {"pairs": [deep]}), ("honeypot.is", trap)])
    monkeypatch.setattr(cli, "run_token", scanner_runner.run_token)
    assert run_main(["scan", ADDR, "--buy-size", "0"]) == 2
    out = capsys.readouterr().out
    assert "Verdict: HONEYPOT" in out and "price impact (a buy size of 0.0 is not a positive number)" in out


def test_scan_options_it_can_use(monkeypatch, capsys) -> None:
    seen = []

    def fake(addr, **kw):
        seen.append(kw)
        return {"verdict": CLEAN, "flags": [], "sources": {}}, 0

    monkeypatch.setattr(cli, "run_token", fake)
    assert run_main(["scan", ADDR, "--buy-size", "50", "--fee-bps", "0", "--max-slippage", "0.5",
                     "--liq", "100", "--lev", "1"]) == 0
    assert (seen[0]["buy_size_usd"], seen[0]["fee_bps_override"], seen[0]["max_slippage_pct"]) == (50.0, 0, 0.5)
    assert "LIQUIDATION MATH" in capsys.readouterr().out
    assert run_main(["calc", "--liq", "100", "--lev", "1"]) == 0        # 1x is a leverage


# ----------------------------- numbers the planner cannot use ---------------


BAD = float("nan")


@pytest.mark.parametrize("kwargs, words", [
    (dict(account_usd=BAD), "account_usd must be a finite number"),
    (dict(account_usd=float("inf")), "account_usd must be a finite number"),
    (dict(stop_price=BAD), "stop_price must be a finite number"),
    (dict(entry_price=float("inf")), "entry_price must be a finite number"),
    (dict(hold_hours=BAD), "hold_hours must be a finite number"),
    (dict(funding_pct_8h=BAD), "funding_pct_8h must be a finite number"),
    (dict(leverage=BAD), "leverage must be a finite number"),
    (dict(leverage=0.0), "leverage must be above zero"),
    (dict(leverage=-3.0), "leverage must be above zero"),
    (dict(tp_r_multiples=[1.0, -1.0]), "take-profit multiples must be above zero"),
    (dict(tp_r_multiples=[0.0]), "take-profit multiples must be above zero"),
    (dict(tp_r_multiples=[BAD]), "take-profit multiples must be above zero"),
    (dict(fee_bps=-1), "fee_bps must be non-negative"),
    (dict(maint_margin=BAD), "maint_margin must be a finite number"),
])
def test_numbers_the_planner_refuses(kwargs, words) -> None:
    base = dict(account_usd=1000.0, risk_pct=1.0, entry_price=1.0, stop_price=0.95)
    base.update(kwargs)
    with pytest.raises(ValueError, match=words):
        compute_plan(**base)


@pytest.mark.parametrize("argv", [
    ["plan", "--account", "nan", "--entry", "1", "--stop", "0.9"],
    ["plan", "--account", "1000", "--entry", "1", "--stop", "nan"],
    ["plan", "--account", "1000", "--entry", "1", "--stop", "0.9", "--hold-hours", "nan"],
    ["plan", "--account", "1000", "--entry", "1", "--stop", "0.9", "--leverage", "0"],
    ["plan", "--account", "1000", "--entry", "1", "--stop", "0.9", "--tp", "-1"],
    ["plan", "--account", "1000", "--entry", "1", "--stop", "0.9", "--venue", "nowhere"],
])
def test_plan_with_unusable_options_exits_3_and_prints_no_plan(capsys, argv) -> None:
    assert run_main(argv) == 3
    captured = capsys.readouterr()
    assert captured.err.startswith("plan: ") and captured.out == "" and "nan" not in captured.out


def test_a_venue_can_be_given_by_its_short_name(capsys) -> None:
    assert run_main(["plan", "--account", "1000", "--entry", "1", "--stop", "0.95", "--venue", "Kraken", "--json"]) in (0, 1, 2)
    inputs = json.loads(capsys.readouterr().out)["inputs"]
    assert inputs["venue"] == "kraken-futures"
    assert inputs["maint_margin_source"].startswith("kraken-futures default schedule as copied")


def test_the_take_profit_option_reaches_the_plan(capsys) -> None:
    assert run_main(["plan", "--account", "1000", "--entry", "1", "--stop", "0.95", "--tp", "4", "--tp", "0.5", "--json"]) == 0
    assert [s["r"] for s in json.loads(capsys.readouterr().out)["tp_scenarios"]] == [4.0, 0.5]


# ----------------------------- leverage the margin cannot carry -------------


def test_margin_posted_at_or_under_the_maintenance_margin_is_a_danger() -> None:
    """50x posts 2% of the position. With a 5% maintenance margin the position is under
    water the moment it opens. 0.7.2 computed a liquidation price 3% on the far side of
    the entry, took its distance as 3%, and printed 'stop is comfortably inside'."""
    plan = compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=100.0, stop_price=99.0,
                        leverage=50.0, maint_margin=0.05)
    assert plan.safety_level == "danger"
    assert plan.liquidation_price == 100.0 and plan.liquidation_distance_pct == 0.0
    assert plan.margin_message == (
        "DANGER: at 50x the margin posted is 2.00% of the position, not above the maintenance "
        "margin of 5.00%. It would be liquidated the moment it opened: lower the leverage."
    )
    text = format_plan(plan)
    assert "comfortably inside" not in text and "(-0.00% from entry)" in text
    # exactly equal is still not above
    equal = compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=100.0, stop_price=99.0,
                         leverage=20.0, maint_margin=0.05)
    assert equal.safety_level == "danger" and "not above the maintenance margin of 5.00%" in equal.margin_message
    just_above = compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=100.0, stop_price=99.9,
                              leverage=19.0, maint_margin=0.05)
    assert just_above.margin_message is None
    # a short the same way: liquidation at the entry, never below it
    short = compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=100.0, stop_price=101.0,
                         leverage=50.0, maint_margin=0.05)
    assert short.liquidation_price == 100.0 and short.safety_level == "danger"
    # and with room to spare nothing is said
    fine = compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=100.0, stop_price=99.0,
                        leverage=10.0, maint_margin=0.05)
    assert fine.margin_message is None and fine.liquidation_price == pytest.approx(100 * (1 - 0.1 + 0.05))


def test_which_side_of_the_entry_liquidation_is_printed_on() -> None:
    long_plan = format_plan(compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=100.0, stop_price=96.0, leverage=5.0))
    short_plan = format_plan(compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=100.0, stop_price=104.0, leverage=5.0))
    assert "Liquidation price:  $80.5000   (-19.50% from entry)" in long_plan
    assert "Liquidation price:  $119.5000   (+19.50% from entry)" in short_plan
    for text in (long_plan, short_plan):
        assert "  Leverage:           5.00x" in text and "  Margin required:    $50.00" in text
        assert "✓ stop is comfortably inside liquidation distance." in text
    warned = format_plan(compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=100.0, stop_price=96.0, leverage=20.0))
    assert "⚠ WARNING: stop (4.00%) is 89% of the way to liquidation (4.50%)." in warned
    danger = format_plan(compute_plan(account_usd=1000.0, risk_pct=1.0, entry_price=100.0, stop_price=94.0, leverage=20.0))
    assert "⛔ DANGER: stop (6.00%) is at or beyond liquidation (4.50%)." in danger


def test_the_edges_of_spot_and_of_the_margin_check() -> None:
    def spot(**kw):
        return compute_plan(account_usd=1000.0, entry_price=1.0, spot=True, **kw)

    assert spot(risk_pct=1.0, stop_price=0.9, leverage=1.0).leverage_used == 1.0        # 1x is no leverage
    with pytest.raises(ValueError, match="cannot be larger than the account"):
        spot(risk_pct=15.0, stop_price=0.9)                                             # 1.5 times the account
    # leveraged: margin 1.5 times the account is a danger, and exactly the account is not
    over = compute_plan(account_usd=1000.0, risk_pct=15.0, entry_price=1.0, stop_price=0.9, leverage=1.0)
    assert over.margin_required_usd == pytest.approx(1500.0) and over.safety_level == "danger"
    assert over.margin_message.startswith("DANGER: the position needs $1,500.00 of margin at 1x")
    exact = compute_plan(account_usd=1000.0, risk_pct=10.0, entry_price=1.0, stop_price=0.9, leverage=1.0)
    assert exact.margin_required_usd == pytest.approx(1000.0) and exact.margin_message is None


# ----------------------------- a leveraged prep uses what it resolved -------


def test_a_leveraged_prep_plans_with_the_funding_and_the_schedule_it_resolved(monkeypatch, capsys) -> None:
    from memecheck.common.mmr_tiers import _from_lower_bounds

    asked = []
    monkeypatch.setattr(cli, "_resolve_funding", lambda funding, symbol: (0.03, None, "resolved", {}))
    monkeypatch.setattr(mmr_tiers, "fetch_kraken_schedule",
                        lambda symbol: asked.append(symbol) or _from_lower_bounds([(0, 0.04, 0.02)]))
    fake_scan(monkeypatch, CLEAN)
    cli._run_prep(prep_args(as_json=True, symbol="XRP", leverage=5.0))
    plan = json.loads(capsys.readouterr().out)["plan"]
    assert asked == ["XRP"]
    assert (plan["inputs"]["funding_pct_8h"], plan["inputs"]["maint_margin"]) == (0.03, 0.02)
    assert plan["inputs"]["maint_margin_source"] == "kraken-futures default schedule, read live (top step)"
    # and a spot prep asks nobody for either
    asked.clear()
    monkeypatch.setattr(cli, "_resolve_funding", lambda funding, symbol: asked.append("funding") or (9.9, None, None, {}))
    cli._run_prep(prep_args(as_json=True))
    assert asked == [] and json.loads(capsys.readouterr().out)["plan"]["inputs"]["funding_pct_8h"] == 0.0


def test_prep_and_cex_watch_options_as_the_parser_reads_them() -> None:
    parser = cli._build_parser()
    args = parser.parse_args(["prep", ADDR, "--chain", "base", "--account", "1", "--entry", "1", "--stop", "0.9"])
    assert (args.chain, args.leverage, args.symbol, args.funding, args.force) == ("base", None, None, None, False)
    assert parser.parse_args(["cex-watch", "XRP"]).alert_repeat == 300.0
    assert parser.parse_args(["watch", ADDR]).alert_repeat == 300.0


# ----------------------------- cex-check and cex-prep: what the ticker lacks -


def test_a_ticker_with_nothing_in_it_is_not_a_clean_screen(monkeypatch, capsys) -> None:
    """Up to 0.7.2 a ticker of {"markPrice": 1.16} gave "No automatic red flags", exit 0."""
    for ticker, missing in (({"symbol": "PF_XRPUSD", "markPrice": 1.16}, 5), ({"symbol": "PF_XRPUSD"}, 5)):
        monkeypatch.setattr(cex_health, "fetch_cex_ticker", lambda symbol, t=ticker: t)
        assert run_main(["cex-check", "XRP"]) == 3
        out = capsys.readouterr().out
        assert out.count("[?]") == missing and f"but {missing} checks did not run" in out
        assert "No automatic red flags" not in out
    full = {"symbol": "PF_XRPUSD", "markPrice": 1.0, "indexPrice": 1.0, "last": 1.0, "bid": 0.9999, "ask": 1.0001,
            "vol24h": 9_000_000, "openInterest": 5_000_000, "change24h": 1.0, "fundingRate": 0.0000001}
    monkeypatch.setattr(cex_health, "fetch_cex_ticker", lambda symbol: full)
    assert run_main(["cex-check", "XRP", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["not_checked"], payload["complete"]) == ([], True)
    # each figure on its own
    for key, words in (("fundingRate", "funding rate"), ("indexPrice", "basis"), ("vol24h", "24h volume"),
                       ("bid", "bid-ask spread"), ("change24h", "24h move")):
        partial = {k: v for k, v in full.items() if k != key}
        _flags, _notes, metrics = cex_health.analyze_cex_perp(partial)
        assert len(metrics["not_checked"]) == 1 and metrics["not_checked"][0].startswith(words)
        assert cex_health.exit_code_for_cex(cex_health.make_cex_verdict([], metrics["not_checked"])) == 3
    assert cex_health.make_cex_verdict(["a flag"], ["x"]).startswith("RISKY")
    assert cex_health.make_cex_verdict(["f"] * cex_health.CEX_HARD_PASS_FLAG_COUNT, ["x"]) == "HARD PASS"
    assert cex_health.exit_code_for_cex(cex_health.make_cex_verdict([])) == 0


def test_cex_prep_says_when_the_funding_rate_is_the_default_and_when_the_screen_is_incomplete(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cex_health, "fetch_cex_ticker", lambda symbol: {"symbol": "PF_XRPUSD", "markPrice": 1.16})
    code = cli._run_cex_prep(cex_args(entry=1.16, stop=1.10))
    out = capsys.readouterr().out
    assert "no funding rate in Kraken's ticker for XRP; using the default +0.0100% per 8h" in out
    assert "auto-fetched" not in out
    assert "cex-check INCOMPLETE — this is not a clean screen." in out and "5 checks did not run" in out
    assert "cex-check clean" not in out and "TRADE PLAN" in out and code == 3
    (row,) = rows()
    assert row.verdict.startswith("INCOMPLETE") and row.refused is False
    cli._run_cex_prep(cex_args(entry=1.16, stop=1.10, as_json=True))
    gate = json.loads(capsys.readouterr().out)["gate"]
    assert gate["reason"] == "INCOMPLETE (printed with warning)" and len(gate["not_checked"]) == 5


def test_cex_prep_names_the_rate_it_fetched(monkeypatch, capsys) -> None:
    fake_exchange(monkeypatch, "clean")
    cli._run_cex_prep(cex_args())
    out = capsys.readouterr().out
    assert "↻ auto-fetched XRP funding from kraken-futures: +0.0100% per 8h" in out
    assert "✓ cex-check clean — every check ran, no automatic red flags." in out


# ----------------------------- the second review of 0.8.0 -------------------


def test_calc_at_a_leverage_the_margin_cannot_carry(capsys) -> None:
    """250x posts 0.4% of the position against a 0.5% maintenance margin. 0.7.2 printed
    a long's liquidation price above the entry, as 'a 0.1% adverse move wipes you'."""
    assert run_main(["calc", "--liq", "100", "--lev", "250"]) == 0
    out = capsys.readouterr().out
    assert "liq price" not in out and "liquidated at once, on either side" in out
    assert "At 250.0x the margin posted is 0.40% of the position, not above the maintenance margin of 0.50%" in out
    assert run_main(["calc", "--liq", "100", "--lev", "250", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["liquidated_at_once"] is True
    assert [payload["sides"][side]["liq_price"] for side in ("long", "short")] == [100.0, 100.0]
    assert run_main(["calc", "--liq", "100", "--lev", "200", "--json"]) == 0     # exactly at it: still not above
    assert json.loads(capsys.readouterr().out)["liquidated_at_once"] is True
    assert run_main(["calc", "--liq", "100", "--lev", "199", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["liquidated_at_once"] is False and payload["sides"]["long"]["liq_price"] < 100.0 < payload["sides"]["short"]["liq_price"]


def test_the_default_funding_rate_is_named_as_the_default_in_json_too(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cex_health, "fetch_cex_ticker", lambda symbol: {"symbol": "PF_XRPUSD", "markPrice": 1.16})
    cli._run_cex_prep(cex_args(entry=1.16, stop=1.10, as_json=True))
    note = json.loads(capsys.readouterr().out)["plan"]["funding_resolution"]["note"]
    assert note == "no funding rate in Kraken's ticker for XRP; using the default +0.0100% per 8h"


def test_the_edges_of_the_scan_options(monkeypatch, capsys) -> None:
    seen = []
    monkeypatch.setattr(cli, "run_token", lambda addr, **kw: seen.append(kw) or ({"verdict": CLEAN, "flags": [], "sources": {}}, 0))
    for extra in (["--buy-size", "1"], ["--buy-size", "0.5"], ["--fee-bps", "9999"], ["--fee-bps", "0"]):
        assert run_main(["scan", ADDR] + extra) == 0, extra
    assert len(seen) == 4
    assert run_main(["scan", ADDR, "--fee-bps", "10000"]) == 3 and len(seen) == 5      # scanned, and not a clean exit
    assert "--fee-bps has to be between 0 and 9999" in capsys.readouterr().err


# ----------------------------- lines the fifth review found no test watching --


def strict_json(text: str) -> object:
    """Parsed the way a parser that knows no NaN or Infinity parses it."""
    def not_json(name: str) -> None:
        raise AssertionError(f"{name} in what was printed as JSON")

    return json.loads(text, parse_constant=not_json)


@pytest.mark.parametrize("argv", [
    ["calc", "--liq", "1e308", "--lev", "0.5", "--json"],
    ["plan", "--account", "1000", "--entry", "100", "--stop", "99", "--leverage", "250", "--funding", "0", "--json"],
    ["prep", ADDR, "--account", "1000", "--entry", "100", "--stop", "99", "--leverage", "250", "--funding", "0", "--json"],
    ["cex-prep", "XRP", "--account", "1000", "--entry", "2", "--stop", "1.98", "--leverage", "250", "--json"],
])
def test_every_command_that_prints_json_prints_json(monkeypatch, capsys, argv) -> None:
    """Each of these holds a figure that is infinite (a liquidation price past any float, a
    stop measured against a liquidation distance of zero). `json.dumps` writes that as
    `Infinity`; every print site has to go through the same cleaning."""
    fake_scan(monkeypatch, CLEAN)
    fake_exchange(monkeypatch, "clean")
    with pytest.raises(SystemExit):
        cli.main(argv)
    printed = capsys.readouterr().out
    assert "Infinity" not in printed and "NaN" not in printed
    payload = strict_json(printed)
    holds_null = json.dumps(payload).count("null")
    assert holds_null >= 1, argv                        # the figure is there, as null


def test_the_journal_as_json_is_json(capsys) -> None:
    journal.log_entry(venue="dex", symbol_or_addr=ADDR, side="long", account_usd=1000.0, entry_price=1.0,
                      stop_price=0.9, leverage=float("inf"), position_notional_usd=100.0, risk_usd=10.0,
                      verdict=CLEAN, refused=False, forced=False)
    assert rows()[0].leverage == float("inf")           # the journal can hold it
    assert run_main(["journal", "--json"]) == 0
    printed = capsys.readouterr().out
    (entry,) = strict_json(printed)
    assert "Infinity" not in printed and entry["leverage"] is None and entry["position_notional_usd"] == 100.0


def flagged_exchange(monkeypatch, flags: list, not_checked: list) -> str:
    verdict = cex_health.make_cex_verdict(flags, not_checked)
    monkeypatch.setattr(cex_health, "fetch_cex_ticker", lambda symbol: {"symbol": "PF_XRPUSD"})
    monkeypatch.setattr(
        cex_health, "analyze_cex_perp",
        lambda ticker, side=None: (list(flags), ["a note"], {"funding_per_8h_pct": 0.01, "not_checked": list(not_checked)}),
    )
    return verdict


@pytest.mark.parametrize("numbers, plan_printed", [(dict(), True), (dict(leverage=-3.0), False)])
def test_the_cex_prep_screen_lists_its_flags_and_what_it_did_not_check(monkeypatch, capsys, numbers, plan_printed) -> None:
    flags = ["funding is extreme", "basis blown out"]
    verdict = flagged_exchange(monkeypatch, flags, ["24h volume (not in the ticker)"])
    assert verdict.startswith("RISKY")
    assert cli._run_cex_prep(cex_args(**numbers)) == 1
    out = capsys.readouterr().out
    assert "  [!] funding is extreme" in out and "  [!] basis blown out" in out and "(none)" not in out
    assert "NOT CHECKED" in out and "  [?] 24h volume (not in the ticker)" in out
    assert f"Verdict: {verdict}" in out and "Side: LONG (inferred from entry/stop)" in out and "  a note" in out
    assert ("TRADE PLAN" in out) is plan_printed and ("⛔ NO PLAN" in out) is not plan_printed
    # no flags at all is said as "(none)"
    flagged_exchange(monkeypatch, [], [])
    cli._run_cex_prep(cex_args(**numbers))
    assert "  (none)" in capsys.readouterr().out


def test_a_hard_pass_screen_with_no_plan_says_both(monkeypatch, capsys) -> None:
    verdict = flagged_exchange(monkeypatch, ["a", "b", "c", "d", "e"], [])
    assert verdict == "HARD PASS"
    assert cli._run_cex_prep(cex_args(leverage=-3.0, force=True)) == 2          # --force prints a plan; there is none
    out = capsys.readouterr().out
    assert out.count("  [!] ") == 5 and "The screen above says HARD PASS." in out and "⛔ NO PLAN" in out
    assert cli._run_cex_prep(cex_args(leverage=-3.0, force=True, as_json=True)) == 2
    gate = json.loads(capsys.readouterr().out)["gate"]
    assert gate["force"] is True and gate["reason"] == "HARD PASS" and gate["refused"] is True


def test_what_the_no_plan_rows_of_the_journal_hold(monkeypatch, capsys) -> None:
    """A run without a plan is in the journal with the numbers that were typed, where they are
    numbers: the risk in dollars, the leverage asked for, zero for what is not a number."""
    fake_scan(monkeypatch, CLEAN)
    cli._run_prep(prep_args(account=2000.0, risk=1.5, entry=float("nan"), stop=0.9))
    capsys.readouterr()
    (row,) = rows()
    assert (row.venue, row.account_usd, row.entry_price, row.stop_price) == ("dex", 2000.0, 0.0, 0.9)
    assert row.risk_usd == pytest.approx(30.0) and row.leverage == 1.0 and row.refused is True
    flagged_exchange(monkeypatch, [], ["24h volume (not in the ticker)"])
    cli._run_cex_prep(cex_args(account=2000.0, risk=1.5, entry=1.0, stop=1.0, leverage=7.0, as_json=True))
    assert json.loads(capsys.readouterr().out)["gate"]["no_plan"] == "entry_price and stop_price cannot be equal"
    newest = rows()[0]
    assert (newest.venue, newest.leverage, newest.entry_price, newest.stop_price) == ("cex", 7.0, 1.0, 1.0)
    assert newest.risk_usd == pytest.approx(30.0) and newest.account_usd == 2000.0 and newest.refused is True
    assert newest.notes == "no plan: entry_price and stop_price cannot be equal"
    # what the screen did not check is in the gate of the JSON as well
    cli._run_cex_prep(cex_args(entry=1.0, stop=1.0, as_json=True))
    gate = json.loads(capsys.readouterr().out)["gate"]
    assert gate["not_checked"] == ["24h volume (not in the ticker)"] and gate["force"] is False


def test_a_take_profit_past_any_float_is_no_plan(capsys) -> None:
    assert run_main(["plan", "--account", "1000", "--entry", "100", "--stop", "96", "--tp", "1e308"]) == 3
    captured = capsys.readouterr()
    assert captured.out == "" and "beyond what can be planned with" in captured.err
    assert run_main(["plan", "--account", "1e308", "--risk", "100", "--entry", "1", "--stop", "0.9"]) == 3
    assert "position notional usd did not come out as a finite number" in capsys.readouterr().err
    assert run_main(["plan", "--account", "1e308", "--entry", "1", "--stop", "0.9", "--json"]) == 0    # this one is finite
    strict_json(capsys.readouterr().out)


def test_with_no_size_to_simulate_the_price_impact_is_listed_as_not_checked(monkeypatch, capsys) -> None:
    """Entry equal to stop, or an entry of zero: the risk and the stop give no purchase size.
    The scan is told so, and lists the price impact under NOT CHECKED."""
    calls = fake_scan(monkeypatch, CLEAN)
    for numbers in (dict(entry=1.0, stop=1.0), dict(entry=0.0, stop=0.9)):
        assert cli._run_prep(prep_args(**numbers)) == 3
        size = calls[-1]["buy_size_usd"]
        assert size != size                              # not-a-number: handed on, for the scan to list
    capsys.readouterr()
    deep = {"chainId": "ethereum", "dexId": "uniswap", "pairAddress": "0xpool",
            "baseToken": {"symbol": "TOK", "address": ADDR}, "quoteToken": {"symbol": "Q", "address": "0xquote"},
            "priceUsd": "0.5", "priceNative": "0.0033", "liquidity": {"usd": 5_000_000.0},
            "volume": {"h24": 2_500_000.0}, "txns": {"h24": {"buys": 500, "sells": 480}},
            "marketCap": 50_000_000.0, "fdv": 50_000_000.0, "pairCreatedAt": 1_000_000_000_000}
    fine = {"honeypotResult": {"isHoneypot": False}, "simulationSuccess": True,
            "simulationResult": {"buyTax": 0, "sellTax": 0}, "contractCode": {"openSource": True}, "flags": []}
    answers(monkeypatch, [("dexscreener.com/latest/dex/tokens", {"pairs": [deep]}), ("honeypot.is", fine)])
    monkeypatch.setattr(scanner_runner, "run_token", REAL_RUN_TOKEN)
    assert cli._run_prep(prep_args(entry=1.0, stop=1.0)) == 3
    out = capsys.readouterr().out
    assert "price impact (a buy size of nan is not a positive number)" in out and "Verdict: INCOMPLETE" in out
