"""The maintenance-margin schedule behind every leveraged plan.

Up to 0.7.2 one table, 0.4% up to $50,000, stood for every Kraken contract and was
called Kraken's published schedule. It is not: Kraken's lowest maintenance margin
is 0.5% and most contracts start far higher. At larger sizes the difference can
go either way. The built-in tables are now a copy of Kraken's own endpoint,
checked here against a saved answer from it, and the commands read the live one.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from memecheck import cli
from memecheck.common import http as http_mod
from memecheck.common import mmr_tiers
from memecheck.common.mmr_tiers import (
    KRAKEN_SNAPSHOT_DATE,
    MMRTier,
    fetch_kraken_schedule,
    kraken_table,
    lookup_mmr_tier,
    schedule_from_kraken_levels,
    step_for,
)
from memecheck.common.position import compute_plan, format_plan

SAVED = Path(__file__).parent / "fixtures" / "kraken_instruments_2026-12-28.json"
INF = float("inf")


@pytest.fixture(scope="module")
def saved() -> dict:
    return json.loads(SAVED.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def schedules(saved) -> dict:
    """symbol (PF_XBTUSD ...) -> schedule, for every perpetual in the saved answer."""
    return {i["symbol"]: schedule_from_kraken_levels(i["marginLevels"]) for i in saved["instruments"]}


# ----------------------------- the built-in copy ----------------------------


def test_the_saved_answer_is_the_one_the_tables_were_copied_from(saved, schedules) -> None:
    assert KRAKEN_SNAPSHOT_DATE == "2026-12-28" and KRAKEN_SNAPSHOT_DATE in SAVED.name
    assert len(saved["instruments"]) == 195
    assert all(s is not None for s in schedules.values())       # every one of them can be read


def test_every_built_in_kraken_table_is_krakens_own(schedules) -> None:
    assert len(mmr_tiers._KRAKEN_BY_SYMBOL) == 18               # BTC twice (XBT), ETH, SOL, 14 more
    for symbol, table in mmr_tiers._KRAKEN_BY_SYMBOL.items():
        on_kraken = "PF_XBTUSD" if symbol in ("BTC", "XBT") else f"PF_{symbol}USD"
        assert schedules[on_kraken] == table, symbol
    assert len(mmr_tiers._KRAKEN_MAJOR_SYMBOLS) == 14
    # and no contract outside the list shares the fourteen's schedule
    shared = sorted(s[3:-3] for s, sched in schedules.items() if sched == mmr_tiers._KRAKEN_MAJOR)
    assert shared == sorted(mmr_tiers._KRAKEN_MAJOR_SYMBOLS)


def test_the_fallback_for_other_symbols_is_a_strict_list_that_exists_at_kraken(schedules) -> None:
    counts: dict = {}
    for sched in schedules.values():
        counts[sched] = counts.get(sched, 0) + 1
    # the most common list starts at 2.5%, and 58 contracts start higher: not a safe guess
    assert counts[mmr_tiers._KRAKEN_COMMON] == 65 == max(counts.values())
    first = [sched[0].mmr for sched in schedules.values()]
    common = mmr_tiers._KRAKEN_COMMON[0].mmr
    assert common == 0.025
    assert (sum(f < common for f in first), sum(f > common for f in first)) == (72, 58)
    assert sorted(set(first)) == [0.005, 0.01, 0.02, 0.025, 0.05, 0.1]
    # the fallback: 5% from the first dollar, a list 55 contracts have
    strict = mmr_tiers._KRAKEN_STRICT
    assert counts[strict] == 55 and strict[0].mmr == 0.05 and strict[0].max_leverage == 10
    assert sum(f <= strict[0].mmr for f in first) == 194 == len(first) - 1
    assert [s for s, sched in schedules.items() if sched[0].mmr > strict[0].mmr] == ["PF_OPENAIXUSD"]


def test_the_default_list_is_not_the_only_one_kraken_publishes(saved) -> None:
    """The tool reads `marginLevels`. The same answer carries named, stricter schedules."""
    rows = saved["instruments"]
    assert all(row["retailSameAsDefault"] for row in rows) and len(rows) == 195
    names: dict = {}
    for row in rows:
        for name in row["scheduleNames"]:
            names[name] = names.get(name, 0) + 1
    assert names == {"dlt": 140, "dlt_onboarding": 140, "europa": 136, "europa_crypto": 136}
    btc = next(row for row in rows if row["symbol"] == "PF_XBTUSD")
    first = {(name, cls): (levels[0]["initialMargin"], levels[0]["maintenanceMargin"])
             for name, schedule in btc["marginSchedules"].items() for cls, levels in schedule.items()}
    assert first[("europa", "retail")] == first[("europa", "professional")] == (0.1, 0.05)
    assert first[("dlt", "retail")] == (0.5, 0.25) and first[("dlt", "professional")] == (0.02, 0.01)
    default = (btc["marginLevels"][0]["initialMargin"], btc["marginLevels"][0]["maintenanceMargin"])
    assert default == (0.01, 0.005)
    assert all(maintenance >= default[1] for _initial, maintenance in first.values())    # none is laxer
    # and not every one is stricter: level by level, some equal the default list
    def as_rows(levels):
        return [(l["numNonContractUnits"], l["initialMargin"], l["maintenanceMargin"]) for l in levels]

    relation = {(name, cls): ("same" if as_rows(levels) == as_rows(btc["marginLevels"]) else "different")
                for name, schedule in btc["marginSchedules"].items() for cls, levels in schedule.items()}
    assert relation[("europa", "retail")] == "different"
    assert set(relation.values()) <= {"same", "different"}


def test_what_0_7_2_called_krakens_schedule_matches_no_contract(schedules) -> None:
    lowest = min(sched[0].mmr for sched in schedules.values())
    assert lowest == 0.005 > 0.004                               # the old first tier was 0.4%
    assert sorted(s for s, sched in schedules.items() if sched[0].mmr == lowest) == [
        "PF_ETHUSD", "PF_SOLUSD", "PF_XBTUSD"]
    assert schedules["PF_XRPUSD"][0].mmr == 0.01                 # the README's own example symbol
    starts_at_2_5_or_more = sum(sched[0].mmr >= 0.025 for sched in schedules.values())
    assert starts_at_2_5_or_more == 123                          # of 195


def test_maintenance_is_half_of_initial_on_every_level(saved) -> None:
    for instrument in saved["instruments"]:
        for level in instrument["marginLevels"]:
            assert level["maintenanceMargin"] == pytest.approx(level["initialMargin"] / 2)


# ----------------------------- reading a schedule ---------------------------


def test_a_schedule_is_read_level_by_level() -> None:
    levels = [
        {"numNonContractUnits": 0, "initialMargin": 0.02, "maintenanceMargin": 0.01},
        {"numNonContractUnits": 2_000_000, "initialMargin": 0.04, "maintenanceMargin": 0.02},
        {"numNonContractUnits": 5_000_000, "initialMargin": 0.3, "maintenanceMargin": 0.15},
    ]
    assert schedule_from_kraken_levels(levels) == (
        MMRTier(2_000_000, 0.01, 50, 0.02),
        MMRTier(5_000_000, 0.02, 25, 0.04),
        MMRTier(INF, 0.15, 3, 0.3),                             # 1 / 0.3 = 3.33: three times, not four
    )
    assert schedule_from_kraken_levels(list(reversed(levels))) == schedule_from_kraken_levels(levels)


@pytest.mark.parametrize("bad", [
    None, [], "levels", [None],
    [{"initialMargin": 0.02, "maintenanceMargin": 0.01}],                                  # no lower limit
    [{"contracts": 0, "initialMargin": 0.02, "maintenanceMargin": 0.01}],                  # an inverse contract
    [{"numNonContractUnits": 0, "initialMargin": "0.02", "maintenanceMargin": 0.01}],      # a string
    [{"numNonContractUnits": 0, "initialMargin": True, "maintenanceMargin": 0.01}],
    [{"numNonContractUnits": 0, "initialMargin": 0.01, "maintenanceMargin": 0.02}],        # maintenance above initial
    [{"numNonContractUnits": 0, "initialMargin": 0.02, "maintenanceMargin": 0}],
    [{"numNonContractUnits": 0, "initialMargin": 1.5, "maintenanceMargin": 0.5}],
    [{"numNonContractUnits": -1, "initialMargin": 0.02, "maintenanceMargin": 0.01}],
    [{"numNonContractUnits": 1000, "initialMargin": 0.02, "maintenanceMargin": 0.01}],     # does not start at zero
    [{"numNonContractUnits": 0, "initialMargin": 0.02, "maintenanceMargin": 0.01}] * 2,    # the same limit twice
    [{"numNonContractUnits": 0, "initialMargin": 0.02, "maintenanceMargin": 0.02}],        # maintenance equal to initial
    [{"numNonContractUnits": 0, "initialMargin": 0.02, "maintenanceMargin": 0.01},
     {"numNonContractUnits": 5, "initialMargin": 0.04, "maintenanceMargin": 0.02},
     {"numNonContractUnits": 5, "initialMargin": 0.05, "maintenanceMargin": 0.025}],       # a limit repeated, margins all different
])
def test_a_schedule_that_cannot_be_read_is_none(bad) -> None:
    assert schedule_from_kraken_levels(bad) is None


def test_two_levels_may_ask_for_the_same_margins() -> None:
    # what must not repeat is the lower limit, not the margins
    same_margins = [{"numNonContractUnits": 0, "initialMargin": 0.02, "maintenanceMargin": 0.01},
                    {"numNonContractUnits": 10, "initialMargin": 0.02, "maintenanceMargin": 0.01}]
    schedule = schedule_from_kraken_levels(same_margins)
    assert schedule is not None and [t.max_notional_usd for t in schedule] == [10.0, INF]


def test_a_level_that_asks_for_the_whole_position_as_margin_is_readable() -> None:
    levels = [{"numNonContractUnits": 0, "initialMargin": 0.5, "maintenanceMargin": 0.25},
              {"numNonContractUnits": 1000, "initialMargin": 1.0, "maintenanceMargin": 0.5}]
    schedule = schedule_from_kraken_levels(levels)
    assert schedule is not None and [t.max_leverage for t in schedule] == [2, 1]
    assert schedule[1].initial_margin == 1.0


def test_a_level_starts_at_its_lower_limit() -> None:
    btc = kraken_table("BTC")[0]
    assert step_for(btc, 999_999.99).mmr == 0.005
    assert step_for(btc, 1_000_000).mmr == 0.01                 # exactly on the limit: the upper level
    assert step_for(btc, 0).mmr == 0.005
    assert step_for(btc, 149_999_999).mmr == 0.15
    assert step_for(btc, 150_000_000).mmr == 0.25 == step_for(btc, 10**12).mmr
    assert step_for(btc, 10**12).max_notional_usd == INF


def test_which_built_in_table_a_symbol_gets() -> None:
    assert kraken_table("btc") == kraken_table("$BTC") == (mmr_tiers._KRAKEN_BTC, "BTC's")
    assert kraken_table("XBT")[0] is mmr_tiers._KRAKEN_BTC
    assert kraken_table("XRP")[1] == "XRP's" and kraken_table("XRP")[0] is mmr_tiers._KRAKEN_MAJOR
    strict = mmr_tiers._KRAKEN_STRICT
    assert kraken_table("WIF") == (strict, "WIF is not in it, so a strict one (5% from the first dollar)")
    assert kraken_table(None) == (strict, "no symbol given, so a strict one (5% from the first dollar)")
    assert kraken_table("") == kraken_table(None)
    assert lookup_mmr_tier("kraken-futures", None, 5_000).mmr == 0.05
    assert lookup_mmr_tier("kraken-futures", "NOTLISTED", 300_000).mmr == 0.10
    assert lookup_mmr_tier("kraken-futures", "XRP", 5_000).mmr == 0.01
    assert lookup_mmr_tier(None, "ETH", 600_000).mmr == 0.01     # ETH steps up at $500,000
    assert lookup_mmr_tier("KRAKEN-FUTURES", "SOL", 150_000).mmr == 0.005
    assert lookup_mmr_tier("kraken-futures", "SOL", 250_000).mmr == 0.01


def test_placeholder_venues_and_unknown_ones() -> None:
    assert mmr_tiers.PLACEHOLDER_VENUES == ("bybit", "deribit")
    assert mmr_tiers.supported_venues() == ["bybit", "deribit", "kraken-futures"]
    assert lookup_mmr_tier("bybit", "BTC", 2_000_000).mmr == 0.004        # up to and including the ceiling
    assert lookup_mmr_tier("bybit", "BTC", 2_000_001).mmr == 0.005
    assert lookup_mmr_tier("bybit", "BTC", 10**12).mmr == 0.025
    assert lookup_mmr_tier("deribit", "ETH", 50_000).initial_margin is None
    assert lookup_mmr_tier("somewhere-else", "BTC", 10**9).mmr == 0.005


# ----------------------------- the live read --------------------------------


def test_the_live_read_finds_the_symbols_contract(monkeypatch, saved, schedules) -> None:
    urls = []
    monkeypatch.setattr(http_mod, "get_json", lambda url, timeout=15: urls.append(url) or saved)
    assert fetch_kraken_schedule("btc") == schedules["PF_XBTUSD"]        # BTC is XBT at Kraken
    assert fetch_kraken_schedule("$WIF") == schedules["PF_WIFUSD"]
    assert fetch_kraken_schedule("WIF")[0].mmr == 0.01 < mmr_tiers._KRAKEN_COMMON[0].mmr
    assert fetch_kraken_schedule("NOTLISTED") is None
    assert set(urls) == {"https://futures.kraken.com/derivatives/api/v3/instruments"}


@pytest.mark.parametrize("answer", [{"_error": "HTTP 503"}, [], {"instruments": None}, {"result": "success"},
                                    {"instruments": [{"symbol": "PF_XRPUSD", "marginLevels": "soon"}]}])
def test_the_live_read_gives_none_when_it_cannot_be_trusted(monkeypatch, answer) -> None:
    monkeypatch.setattr(http_mod, "get_json", lambda url, timeout=15: answer)
    assert fetch_kraken_schedule("XRP") is None


# ----------------------------- what it does to a plan -----------------------


def plan(**over):
    base = dict(account_usd=10_000.0, risk_pct=1.0, entry_price=1.0, stop_price=0.98, leverage=20.0)
    base.update(over)
    return compute_plan(**base)


def test_liquidation_is_nearer_than_0_7_2_showed(schedules) -> None:
    """XRP at 20x. 0.7.2 used 0.4%; Kraken's schedule says 1%."""
    old = plan(maint_margin=0.004)
    new = plan(symbol="XRP", mmr_schedule=schedules["PF_XRPUSD"])
    assert old.liquidation_distance_pct == pytest.approx((1 / 20 - 0.004) * 100)      # 4.6%
    assert new.liquidation_distance_pct == pytest.approx((1 / 20 - 0.01) * 100)       # 4.0%
    assert new.maint_margin == 0.01
    assert new.maint_margin_source == "kraken-futures default schedule, read live (step up to $2,000,000)"
    assert new.maint_margin_from_venue_schedule is True and old.maint_margin_from_venue_schedule is False
    assert new.sl_to_liq_ratio > old.sl_to_liq_ratio
    assert new.position_notional_usd == pytest.approx(10_000 * 0.01 / 0.02) == old.position_notional_usd


def test_btc_example_uses_kraken_even_when_the_old_table_was_higher(schedules) -> None:
    trade = dict(account_usd=100_000, risk_pct=1, entry_price=100, stop_price=99, leverage=50)
    old = plan(**trade, maint_margin=0.01)
    assert (old.liquidation_distance_pct, old.safety_level) == (1.0, "danger")
    for schedule in (None, schedules["PF_XBTUSD"]):
        current = plan(**trade, symbol="BTC", mmr_schedule=schedule)
        assert current.position_notional_usd == 100_000
        assert current.maint_margin == 0.005
        assert (current.liquidation_distance_pct, current.safety_level) == (1.5, "ok")
    for name in ("README.md", "CHANGELOG.md"):
        text = " ".join((Path(__file__).parents[1] / name).read_text(encoding="utf-8").split())
        assert "a $100,000 BTC position at 50× with a 1% stop triggered DANGER in 0.7.2" in text
        assert "margin is 0.5% and the estimated liquidation distance is 1.5%" in text


def test_a_typical_alt_is_much_nearer(schedules) -> None:
    ape = plan(symbol="APE", mmr_schedule=schedules["PF_APEUSD"])
    assert ape.maint_margin == 0.025                             # from the first dollar
    assert ape.liquidation_distance_pct == pytest.approx((1 / 20 - 0.025) * 100)      # 2.5%, not 4.6%
    assert ape.sl_distance_pct == pytest.approx(2.0)
    assert ape.safety_level == "warn"                            # a 2% stop is 80% of the way there


def test_the_step_follows_the_size_of_the_position(schedules) -> None:
    # $5,000 and $30,000 positions on a contract that steps from 2.5% to 5% at $25,000
    small = plan(account_usd=10_000.0, leverage=10.0, symbol="APE", mmr_schedule=schedules["PF_APEUSD"])
    large = plan(account_usd=60_000.0, leverage=10.0, symbol="APE", mmr_schedule=schedules["PF_APEUSD"])
    assert (small.position_notional_usd, large.position_notional_usd) == (pytest.approx(5_000), pytest.approx(30_000))
    assert (small.maint_margin, large.maint_margin) == (0.025, 0.05)
    assert "step up to $25,000" in small.maint_margin_source
    assert "step up to $250,000" in large.maint_margin_source


def test_leverage_the_venue_does_not_offer_is_a_danger(schedules) -> None:
    ape = schedules["PF_APEUSD"]                                 # 5% initial margin: 20x at most
    assert ape[0].initial_margin == 0.05 and ape[0].max_leverage == 20
    fine = plan(leverage=20.0, symbol="APE", mmr_schedule=ape)
    assert fine.margin_message is None
    too_much = plan(leverage=25.0, symbol="APE", mmr_schedule=ape)
    assert too_much.safety_level == "danger"
    assert too_much.margin_message == (
        "DANGER: at this size kraken-futures asks for 5% initial margin, which caps leverage "
        "at 20x. 25x cannot be opened."
    )
    assert "⛔ DANGER: at this size kraken-futures asks for 5% initial margin" in format_plan(too_much)
    # an explicit margin, and the placeholder venues, have no initial margin to cap leverage with
    assert plan(leverage=100.0, maint_margin=0.001).margin_message is None
    assert plan(leverage=100.0, venue="bybit", symbol="BTC").margin_message is None
    # the stand-in list caps leverage too, and says that it is a stand-in
    guessed = plan(leverage=20.0, symbol="WIF")
    assert guessed.margin_message.startswith(
        "DANGER: at this size the strict stand-in list (this contract's own kraken-futures list was "
        "not read) asks for 10% initial margin, which caps leverage at 10x. 20x cannot be opened.")
    # both readings at once: 25x is over the cap, and its 4% posted is under the 5% of a larger step
    both = plan(account_usd=60_000.0, leverage=25.0, symbol="APE", mmr_schedule=ape)
    assert both.maint_margin == 0.05 and both.margin_message.count("DANGER") == 2


def test_where_the_margin_came_from_is_printed() -> None:
    assert plan().maint_margin_source == "default 0.5%"
    assert plan(symbol="XRP").maint_margin_source == (
        "kraken-futures default schedule as copied 2026-12-28: XRP's (step up to $2,000,000)")
    assert plan(symbol="WIF").maint_margin_source == (
        "kraken-futures default schedule as copied 2026-12-28: WIF is not in it, so a strict one "
        "(5% from the first dollar) (step up to $250,000)")
    assert plan(venue="kraken-futures").maint_margin == 0.05          # no symbol: the strict list
    assert plan(venue="Kraken", symbol="xrp").maint_margin == 0.01
    # Only the contract's own list counts as "the venue's schedule". The strict stand-in
    # is a guess, so the reminder about margin rising with size stays for it. (The symbol
    # NOT exists at Kraken: the reminder used to be chosen by looking for "NOT" in a label.)
    assert plan(symbol="XRP").maint_margin_from_venue_schedule is True
    assert "tiered maintenance margin" not in format_plan(plan(symbol="XRP", leverage=5.0))
    for unknown in ("NOT", "WIF", None):
        guessed = plan(symbol=unknown, venue="kraken-futures", leverage=5.0)
        assert guessed.maint_margin_from_venue_schedule is False and guessed.maint_margin == 0.05
        assert "tiered maintenance margin on large positions." in format_plan(guessed)
    assert plan(venue="bybit", symbol="BTC").maint_margin_source == (
        "bybit placeholder tier (≤$2,000,000), NOT the venue's schedule")
    assert plan(venue="elsewhere").maint_margin_source == "default 0.5% (venue 'elsewhere' not recognised)"
    assert plan(venue="bybit", symbol="BTC").maint_margin_from_venue_schedule is False
    assert plan(maint_margin=0.02, symbol="XRP").maint_margin_source == "explicit (0.0200)"
    huge = plan(account_usd=10**10, symbol="BTC")
    assert huge.maint_margin == 0.25 and huge.maint_margin_source.endswith("BTC's (top step)")


# ----------------------------- the commands ---------------------------------


def plan_args(**over) -> argparse.Namespace:
    base = dict(cmd="plan", account=10_000.0, risk=1.0, entry=1.0, stop=0.98, leverage=20.0, tp=None,
                maint_margin=None, fee_bps=10, funding=0.01, symbol=None, hold_hours=24.0, venue=None,
                as_json=True)
    base.update(over)
    return argparse.Namespace(**base)


def run_plan(capsys, **over) -> dict:
    cli._run_plan(plan_args(**over))
    return json.loads(capsys.readouterr().out)["inputs"]


def test_plan_reads_krakens_schedule_live_when_a_symbol_is_given(monkeypatch, capsys, schedules) -> None:
    asked = []

    def live(symbol):
        asked.append(symbol)
        return schedules["PF_XRPUSD"]

    monkeypatch.setattr(mmr_tiers, "fetch_kraken_schedule", live)
    inputs = run_plan(capsys, symbol="XRP")
    assert asked == ["XRP"]
    assert inputs["maint_margin"] == 0.01
    assert inputs["maint_margin_source"] == "kraken-futures default schedule, read live (step up to $2,000,000)"
    assert run_plan(capsys, symbol="XRP", venue="kraken-futures")["maint_margin"] == 0.01
    assert run_plan(capsys, symbol="XRP", venue="Kraken")["maint_margin"] == 0.01
    assert asked == ["XRP", "XRP", "XRP"]


def test_plan_falls_back_to_the_built_in_copy_and_says_so(monkeypatch, capsys) -> None:
    def broken(symbol):
        raise OSError("no route to host")

    for unreachable in (lambda symbol: None, broken):
        monkeypatch.setattr(mmr_tiers, "fetch_kraken_schedule", unreachable)
        inputs = run_plan(capsys, symbol="XRP")
        assert inputs["maint_margin"] == 0.01
        assert inputs["maint_margin_source"].startswith("kraken-futures default schedule as copied 2026-12-28: XRP's")


def test_plan_does_not_ask_kraken_when_it_has_no_reason_to(monkeypatch, capsys, schedules) -> None:
    # A recorder, not an exception: the command catches exceptions from the live read
    # (and falls back), so a "must not be called" that raises would prove nothing.
    asked = []

    def live(symbol):
        asked.append(symbol)
        return schedules["PF_XRPUSD"]

    monkeypatch.setattr(mmr_tiers, "fetch_kraken_schedule", live)
    assert run_plan(capsys)["maint_margin_source"] == "default 0.5%"                       # no symbol
    assert run_plan(capsys, venue="kraken-futures")["maint_margin"] == 0.05               # still no symbol
    assert run_plan(capsys, symbol="XRP", maint_margin=0.03)["maint_margin"] == 0.03      # told explicitly
    bybit = run_plan(capsys, symbol="BTC", venue="bybit")
    assert bybit["maint_margin_source"] == "bybit placeholder tier (≤$2,000,000), NOT the venue's schedule"
    assert asked == []


def test_cex_prep_uses_the_live_schedule(monkeypatch, capsys, schedules) -> None:
    from memecheck.common import cex_health

    monkeypatch.setattr(cex_health, "fetch_cex_ticker", lambda symbol: {"symbol": "PF_APEUSD"})
    monkeypatch.setattr(cex_health, "analyze_cex_perp",
                        lambda ticker, side=None: ([], [], {"funding_per_8h_pct": 0.01, "not_checked": []}))
    monkeypatch.setattr(cex_health, "make_cex_verdict", lambda flags, not_checked=None: "clean")
    monkeypatch.setattr(mmr_tiers, "fetch_kraken_schedule", lambda symbol: schedules[f"PF_{symbol.upper()}USD"])
    args = argparse.Namespace(cmd="cex-prep", symbol="ape", account=10_000.0, risk=1.0, entry=1.0,
                              stop=0.98, leverage=20.0, hold_hours=24.0, force=False, as_json=True)
    cli._run_cex_prep(args)
    plan_out = json.loads(capsys.readouterr().out)["plan"]
    assert plan_out["inputs"]["maint_margin"] == 0.025
    assert plan_out["liquidation"]["distance_pct"] == pytest.approx(2.5)
    assert plan_out["inputs"]["maint_margin_source"].startswith("kraken-futures default schedule, read live")
