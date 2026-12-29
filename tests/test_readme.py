"""What the README, the changelog and the blog post state is checked against the code.

Up to 0.7.2 this project's documents stated a result its own data did not give, a
sample output its rules could not produce and tables that did not match the
constants. Every number and every sample these tests can reach is computed here and
compared with the page, so a document that drifts from the code fails the build.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shlex
from datetime import datetime
from pathlib import Path

import pytest

import memecheck
from memecheck import cli
from memecheck.common import analyzers, jupiter, sources
from memecheck.common import verdict as verdict_mod
from memecheck.common.backtest import _load_labels, _load_tape, replay_corpus
from memecheck.common.cex_health import (
    BASIS_BLOWOUT_PCT,
    ELEVATED_FUNDING_PER_8H_PCT,
    EXTREME_FUNDING_PER_8H_PCT,
)
from memecheck.common.liquidity_math import DEFAULT_FEE_BPS as DEFAULT_POOL_FEE_BPS
from memecheck.common.mmr_tiers import (
    KRAKEN_SNAPSHOT_DATE,
    kraken_table,
    schedule_from_kraken_levels,
    step_for,
)
from memecheck.common.position import DEFAULT_SPOT_FEE_BPS
from memecheck.common.sources import EVM_CHAIN_IDS, normalise_chain
from memecheck.monitor.cex_runner import OI_DROP_FLAG_PCT
from memecheck.monitor.decision import DEFAULT_CONFIG, GAP_ALERT_AFTER, RESUME_AFTER, DecisionConfig
from memecheck.monitor.runner import DEFAULT_ALERT_REPEAT_SECONDS
from tests.test_corpus_replay import CORPUS, EVENTS, joined_as_0_7_2, read_rows
from tests.test_monitor_gaps import REAL_TICK_OFFSETS

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
CHANGELOG = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
BLOG = (ROOT / "blog" / "memecheck.md").read_text(encoding="utf-8")
FIXTURES = ROOT / "tests" / "fixtures"
WIF = FIXTURES / "scan_wif_2026-12-28.json"
PEPE = FIXTURES / "scan_pepe_2026-12-28.json"


def flat(text: str) -> str:
    """The text with every run of whitespace (line breaks included) as one space."""
    return " ".join(text.split())


FLAT_README, FLAT_CHANGELOG, FLAT_BLOG = flat(README), flat(CHANGELOG), flat(BLOG)


def section(title: str) -> str:
    """The README from the heading with this title up to the next heading of the same level."""
    match = re.search(rf"^(#+) {re.escape(title)}\s*$", README, re.M)
    assert match, f"no heading {title!r}"
    level = len(match.group(1))
    rest = README[match.end():]
    nxt = re.search(rf"^#{{1,{level}}} ", rest, re.M)
    return rest[: nxt.start()] if nxt else rest


def fenced(text: str, language: str = "") -> list[str]:
    """The contents of the fenced blocks of this language ("" for a bare fence).

    Read line by line, as a renderer does: a fence opens a block and the next fence
    closes it. (A pattern that looks for "a fence, then text, then a fence" takes the
    closing fence of one block for the opening of the next.)
    """
    blocks: list[str] = []
    inside, wanted, lines = False, False, []
    for line in text.splitlines():
        if line.startswith("```"):
            if not inside:
                inside, wanted, lines = True, line[3:].strip() == language, []
            else:
                if wanted:
                    blocks.append("\n".join(lines) + "\n")
                inside = False
            continue
        if inside:
            lines.append(line)
    assert not inside, "a fenced block is never closed"
    return blocks


def replay_scan(fixture: Path, monkeypatch, *, as_json: bool = False, change=None, **scan_options):
    """Run the scanner on a recorded answer, at the moment it was recorded."""
    data = json.loads(fixture.read_text(encoding="utf-8"))
    answers = dict(data["answers"])
    if change:
        change(answers)
    lookup = lambda url, timeout=15: answers.get(url, {"_error": f"HTTP 404 for {url}"})    # noqa: E731
    monkeypatch.setattr(sources, "get_json", lookup)
    monkeypatch.setattr(jupiter, "get_json", lookup)
    moment = datetime.fromisoformat(data["fetched_at"])

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment

    monkeypatch.setattr(analyzers, "datetime", Frozen)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result, code = memecheck.run_token(data["address"], as_json=as_json, **scan_options)
    return out.getvalue(), result, code


def as_block(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.strip("\n").splitlines()) + "\n"


# ----------------------------- the sample scans ------------------------------


@pytest.mark.parametrize("fixture, exit_code", [(WIF, 1), (PEPE, 1)])
def test_the_sample_scans_are_what_the_scanner_prints(monkeypatch, fixture, exit_code) -> None:
    printed, result, code = replay_scan(fixture, monkeypatch)
    assert code == exit_code and result["not_checked"] == []
    assert as_block(printed) in fenced(section("Sample output"))
    assert "Both end `RISKY` with exit code 1." in FLAT_README


def test_the_exit_simulator_sample_is_what_the_scanner_prints(monkeypatch) -> None:
    printed, result, _code = replay_scan(WIF, monkeypatch, buy_size_usd=100.0)
    shown = printed[printed.index("--- Exit-liquidity simulator ---"):printed.index("--- Contract & holders")]
    assert as_block(shown) in fenced(section("Exit-liquidity simulator"))
    metrics = result["sources"]["exit_simulator"]["metrics"]
    assert metrics["supported"] is True and metrics["jupiter_route_hops"] == 1
    assert "Realistic (Jupiter, 1-hop route)" in shown


def test_what_the_page_says_about_the_wif_answer(monkeypatch) -> None:
    data = json.loads(WIF.read_text(encoding="utf-8"))
    report = next(v for k, v in data["answers"].items() if "rugcheck" in k)
    markets = report["markets"]
    pooled = [m["lp"]["baseUSD"] + m["lp"]["quoteUSD"] for m in markets]
    assert pooled[:2] == sorted(pooled, reverse=True)[:2]         # the two largest pools come first
    locked = 100 * sum(m["lp"]["lpLockedUSD"] for m in markets) / sum(pooled)
    assert (len(markets), markets[0]["lp"]["lpLockedPct"]) == (928, 0)
    sentence = (f"RugCheck lists {len(markets)} pools for this token. The largest one holds no locked "
                f"liquidity and the second largest is {markets[1]['lp']['lpLockedPct']:.1f}% locked; "
                f"across all of them {locked:.1f}% of the pooled dollars are locked.")
    assert sentence in FLAT_README
    assert data["fetched_at"].startswith("2026-12-28") and "as the sources gave them on 2026-12-28" in FLAT_README


def test_the_json_sample_is_part_of_the_real_json(monkeypatch) -> None:
    _printed, result, _code = replay_scan(WIF, monkeypatch, as_json=True)
    (shown,) = [json.loads(b) for b in fenced(section("JSON mode"), "json")]

    def compare(part, whole, path="") -> int:
        if isinstance(part, dict):
            return sum(compare(v, whole[k], f"{path}.{k}") for k, v in part.items())
        if isinstance(part, float):
            assert whole == pytest.approx(part, rel=1e-3), path
        else:
            assert whole == part, path
        return 1

    assert compare(shown, result) >= 20
    assert shown["complete"] is True and shown["not_checked"] == []


def test_the_not_checked_snippet_is_real_output(monkeypatch) -> None:
    def rugcheck_down(answers: dict) -> None:
        for url in list(answers):
            if "rugcheck" in url:
                del answers[url]            # the report and its summary both come back as errors

    printed, result, code = replay_scan(WIF, monkeypatch, change=rugcheck_down)
    assert code == 3 and result["verdict"].startswith("INCOMPLETE")
    snippet = [b for b in fenced(section("Sample output")) if "NOT CHECKED" in b]
    assert len(snippet) == 1 and snippet[0] in as_block(printed)


def test_the_wrong_chain_example_in_the_corrections(monkeypatch) -> None:
    data = json.loads(PEPE.read_text(encoding="utf-8"))
    pairs = next(v for k, v in data["answers"].items() if "dexscreener" in k)["pairs"]
    chains = sorted({p["chainId"] for p in pairs})
    assert (len(pairs), chains) == (30, ["ethereum", "pulsechain"])      # what 0.7.2 added up for "base"
    monkeypatch.setattr(sources, "get_json", lambda url, timeout=15: {"pairs": pairs})
    primary, same_chain, err = sources.fetch_dexscreener(data["address"], "base")
    assert primary is None and err.endswith("DexScreener lists it on: ethereum, pulsechain.")
    assert ("`scan 0x6982…1933 --chain base` (PEPE, which has no pool on Base) reported its Ethereum "
            "and PulseChain pools together as the answer.") in FLAT_README
    assert data["address"].startswith("0x6982") and data["address"].endswith("1933")


# ----------------------------- exit codes and verdicts -----------------------


def test_the_exit_code_table() -> None:
    rows = dict(re.findall(r"^\| `(\d)` \| (.+?) \|$", section("Exit codes (scan)"), re.M))
    assert sorted(rows) == ["0", "1", "2", "3"]
    cases = {
        "0": verdict_mod.make_verdict([], None),
        "1": verdict_mod.make_verdict(["x"], None),
        "2": verdict_mod.make_verdict([], {"is_honeypot": True}),
        "3": verdict_mod.make_verdict([], None, ["a check"]),
    }
    for code, verdict in cases.items():
        assert str(verdict_mod.exit_code_for(verdict, [])) == code
    assert rows["0"] == "Every check ran and none raised a flag"
    assert "`INCOMPLETE`" in rows["3"] and "`NO DATA`" in rows["3"]
    assert verdict_mod.exit_code_for(verdict_mod.make_verdict([], None, ["x"], market_data=False), []) == 3


def test_the_verdict_list() -> None:
    text = section("Verdict thresholds (scan)")
    n = verdict_mod.HARD_PASS_FLAG_COUNT
    assert f"- {n} or more flags → `HARD PASS` (exit 1)" in text
    assert f"- 1–{n - 1} flags → `RISKY — proceed only with money already written off` (exit 1)" in text
    assert verdict_mod.make_verdict(["x"] * n, None) == "HARD PASS"
    assert verdict_mod.make_verdict(["x"] * (n - 1), None) == "RISKY — proceed only with money already written off"
    assert verdict_mod.make_verdict([], {"is_honeypot": True}) == "HONEYPOT — do not buy"
    for line in ("- Honeypot detected → `HONEYPOT — do not buy` (exit 2)",
                 "- 0 flags and no pool found → `NO DATA` (exit 3)",
                 "- 0 flags and one or more checks did not run → `INCOMPLETE` (exit 3)",
                 "- 0 flags and every check ran → no automatic red flags (exit 0)"):
        assert line in text


# ----------------------------- thresholds ------------------------------------


def test_the_threshold_table_is_the_constants() -> None:
    rows = dict(re.findall(r"^\| (`.+?`.*?) \| (.+?) \| ", section("What the thresholds express"), re.M))
    c = DEFAULT_CONFIG
    expected = {
        "`THIN_LIQ_USD`": f"${verdict_mod.THIN_LIQ_USD:,.0f}",
        "`LOW_LIQ_MC_RATIO`": f"{verdict_mod.LOW_LIQ_MC_RATIO:g}",
        "`WASH_VOL_LIQ_RATIO`": f"{verdict_mod.WASH_VOL_LIQ_RATIO:g}×",
        "`DEAD_VOL_LIQ_RATIO`": f"{verdict_mod.DEAD_VOL_LIQ_RATIO:g}×",
        "`HARD_PASS_FLAG_COUNT`": str(verdict_mod.HARD_PASS_FLAG_COUNT),
        "`EXIT_SLIPPAGE_FLAG_PCT` / `_SEVERE`": (f"{verdict_mod.EXIT_SLIPPAGE_FLAG_PCT:g}% / "
                                                 f"{verdict_mod.EXIT_SLIPPAGE_SEVERE_PCT:g}%"),
        "`critical_liq_ratio`": f"{c.critical_liq_ratio:g}",
        "`large_event_pct` (10 s window)": f"−{-c.large_event_pct:g}%",
        "`slow_bleed_60s_pct` / `slow_bleed_300s_pct`": f"−{-c.slow_bleed_60s_pct:g}% / −{-c.slow_bleed_300s_pct:g}%",
        "`slow_bleed_debounce`": f"{c.slow_bleed_debounce} ticks",
        "`EXTREME_FUNDING_PER_8H_PCT`": f"{EXTREME_FUNDING_PER_8H_PCT:g}%",
        "`BASIS_BLOWOUT_PCT`": f"{BASIS_BLOWOUT_PCT:g}%",
    }
    assert rows == expected
    assert "These are hand-set defaults." in section("What the thresholds express")
    assert "calibrated" not in README


def test_the_watch_rules_table_is_the_decision_config() -> None:
    text = section("`watch` decision rules")
    c = DEFAULT_CONFIG
    assert f"| **Critical floor** | $L_t / L_0 < {c.critical_liq_ratio:g}$ | `EXECUTE` | none |" in text
    assert (f"| **Large single event** | $\\Delta L_{{10\\text{{s}}}} \\le {c.large_event_pct:g}\\%$ | `EXECUTE` | "
            f"{c.large_event_debounce} consecutive ticks |") in text
    assert (f"$\\Delta L_{{60\\text{{s}}}} \\le {c.slow_bleed_60s_pct:g}\\%$ AND "
            f"$\\Delta L_{{300\\text{{s}}}} \\le {c.slow_bleed_300s_pct:g}\\%$") in text
    assert f"escalate after {c.slow_bleed_debounce} consecutive ticks" in text
    assert f"| **No reading** | {GAP_ALERT_AFTER} polls in a row gave no reading" in text
    assert DEFAULT_ALERT_REPEAT_SECONDS == 300 and "goes out every 5 minutes" in flat(text)
    # the start-up notice: from which interval the code gives it
    notice = lambda interval: (c.large_event_debounce - 1) * (interval + 1.0) >= 10      # noqa: E731
    assert notice(9.0) and not notice(8.9) and "from `--interval 9`" in flat(text)
    assert "An alert that has been gone for three polls is forgotten" in flat(text)
    assert "a reading more than `2W` old is not used" in flat(text)
    assert "shows the lower of two changes" in flat(text)
    assert "Each rule counts consecutive ticks separately for each reference and fires when either count reaches its threshold" in flat(text)
    assert "the oldest reading inside the last `W` seconds, the only one 0.7.2 used" in flat(text)
    assert RESUME_AFTER == 3 and "The all-clear goes out once three readings have arrived in a row" in flat(text)
    assert "takes its baseline `L_0` from the first reading that has liquidity in it" in flat(text)
    # what a poll is read as
    from memecheck.monitor.source import _event_from_pair
    from tests.test_monitor_gaps import POOL, as_0_7_2_read_the_pool, ds_pair

    assert _event_from_pair(ds_pair(), POOL).liquidity_usd == 2000.0 == as_0_7_2_read_the_pool(ds_pair())
    assert "**A poll's liquidity is the figure 0.7.2 worked out, whenever that is a finite number.**" in flat(text)
    # zero or below: a reading of zero, which is the floor
    for drained in (ds_pair(liquidity={"usd": 2000.0, "base": 2000.0, "quote": "0"}), ds_pair(priceUsd="-0.5")):
        assert as_0_7_2_read_the_pool(drained) <= 0
        assert _event_from_pair(drained, POOL).liquidity_usd == 0.0
    assert ("Figures that put it at zero or below (a reserve of `\"0\"` next to a healthy dollar figure, a negative "
            "price) are a reading of zero, which is the critical floor") in flat(text)
    # above zero: taken as it is, also where mine would have read the dollar figure
    odd = ds_pair(liquidity={"usd": 2000.0, "base": -5.0, "quote": 1.0})
    assert _event_from_pair(odd, POOL).liquidity_usd == as_0_7_2_read_the_pool(odd) == 200.0
    assert "A figure above zero is taken as it is." in flat(text)
    # infinite, or no number: not a reading; read from what else the poll holds, or a poll without a reading
    for not_one in (ds_pair(priceUsd="1e999"), ds_pair(priceUsd="nan"), ds_pair(liquidity={"usd": "1e999"})):
        assert _event_from_pair(not_one, POOL) is None, not_one
    kept = _event_from_pair(ds_pair(liquidity={"usd": 2000.0, "base": 2000.0, "quote": float("inf")}), POOL)
    assert kept.liquidity_usd == pytest.approx(2000.0)
    assert ("A liquidity that comes out infinite, or as no number at all, is not a reading. The poll is then read "
            "from whatever else it holds, and if that is nothing it is a poll without a reading") in flat(text)
    assert "0.7.2 took an infinite figure for a reading, also for its baseline" in flat(text)
    # a channel that failed is tried again on the very next poll, and one try at a time
    from memecheck.monitor.action.alert import AlertGate, DispatchResult
    from memecheck.monitor.decision import ACTION_EXECUTE, KIND_CRITICAL_FLOOR, Decision

    gate, floor = AlertGate(repeat_seconds=300.0), Decision(ACTION_EXECUTE, "r", {}, KIND_CRITICAL_FLOOR)
    failed = [DispatchResult("push", False, "")]
    assert gate.should_send(floor, 0.0) is True and gate.should_send(floor, 5.0) is False
    gate.delivered(floor, failed)
    on_its_way = gate.take_retry(floor)
    assert on_its_way is not None and gate.take_retry(floor) is None
    gate.delivered(floor, failed, on_its_way)
    assert gate.take_retry(floor) is not None
    assert ("A channel that fails to deliver is tried again on every poll on which the alert still holds, which is "
            "when 0.7.2 sent it too") in flat(text)
    assert "while one try is still waiting for its answer no second one is started" in flat(text)
    # 75% off the price halves the quote side of a constant-product pool: sqrt(0.25) = 0.5
    assert 0.25 ** 0.5 == 0.5 and "a 75% sell-off halves it" in flat(text)


def test_the_cex_rules_table() -> None:
    text = section("`cex-watch` decision rules")
    yearly = EXTREME_FUNDING_PER_8H_PCT * 3 * 365
    assert round(yearly) == 55
    assert (f"funding magnitude per 8h reaches {EXTREME_FUNDING_PER_8H_PCT:g}% "
            f"(≈{yearly:.0f}% a year before compounding) or more") in text
    assert f"elevated funding (≥{ELEVATED_FUNDING_PER_8H_PCT:g}% per 8h)" in text
    assert f"mark vs index gap of {BASIS_BLOWOUT_PCT:g}% or more" in text
    assert f"open interest sits {OI_DROP_FLAG_PCT:g}% or more below the baseline" in text
    assert "APY" not in README


# ----------------------------- measured performance --------------------------

NAMES = {"0x12d44f8b4d": "DOGEUS / WETH | Ethereum", "0x76a411f14a": "ASTEROID / WETH | Ethereum",
         "0xc0023e813a": "ODIC / USDT | BSC", "Ak7hDCxDSocD": "SOLANGELES / USDC | Solana"}


def drop_pct(name: str) -> float:
    """Fall from the highest close up to the labelled hour, to the close at that hour."""
    tape = _load_tape(CORPUS / name / "tape.csv")
    (label_ts, _kind), = _load_labels(CORPUS / name / "labels.csv")
    upto = [ev for ev in tape if ev.ts <= label_ts]
    return 100 * (upto[-1].price_usd / max(ev.price_usd for ev in upto) - 1)


def test_the_corpus_table_is_the_replay() -> None:
    text = section("Measured performance")
    events = replay_corpus(CORPUS)
    assert [e.name for e in events] == EVENTS == list(NAMES)
    for e in events:
        row = (f"| {NAMES[e.name]} | −{-drop_pct(e.name):.1f}% | {e.rows:,} | "
               f"{e.alarm_rows} ({100 * e.alarm_rows / e.rows:.0f}%) | "
               f"{'yes' if e.detected else 'no'} | {e.alarm_rows_before_label} of {e.rows_before_label} rows |")
        assert row in text, row
    last = events[-1]
    n = len(events)
    at = {hours: sum(e.detected for e in replay_corpus(CORPUS, tolerance_seconds=hours * 3600)) for hours in (1, 2, 8)}
    on_the_row = {ratio: sum(e.detected for e in replay_corpus(CORPUS, config=DecisionConfig(critical_liq_ratio=ratio)))
                  for ratio in (0.3, 0.4, 0.5, 0.6, 0.7)}
    assert set(on_the_row.values()) == {1}
    assert (f"it is 1 of {n}, at every critical floor from 0.3 to 0.7. Within one hour either side it is "
            f"{at[1]} of {n}, within two hours {at[2]}, within eight hours {at[8]}.") in flat(text)
    assert (at[1], at[2], at[8]) == (2, 3, 4)
    assert (f"the alarm had already been on for {last.alarm_rows_before_label} of the "
            f"{last.rows_before_label} hours before it") in flat(text)
    assert f"an alarm that is always on scores {n} of {n} at any tolerance" in flat(text)
    assert "python -m memecheck backtest --corpus corpus/" in text
    assert "aggregated" not in text and "--output my_corpus/" in text


def test_the_falls_the_blog_post_names() -> None:
    falls = sorted(-drop_pct(name) for name in EVENTS)
    assert (round(falls[0], 1), round(falls[-1], 1)) == (80.3, 85.4)
    assert ("all of them falls of eighty to eighty-five percent (80.3% to 85.4%) from the peak to the hour I "
            "labelled") in FLAT_BLOG
    assert "peak-to-trough" not in BLOG


def test_the_proxy_figures_in_measured_performance() -> None:
    column, volume = [], []
    for name in EVENTS:
        tape = _load_tape(CORPUS / name / "tape.csv")
        (label_ts, _kind), = _load_labels(CORPUS / name / "labels.csv")
        (row,) = [ev for ev in tape if ev.ts == label_ts]
        column.append(row.liquidity_usd / tape[0].liquidity_usd)
        volume.append((row.liquidity_usd / row.price_usd) / (tape[0].liquidity_usd / tape[0].price_usd))
    words = ("stands at {:.2f}, {:.2f}, {:.2f} and {:.2f} times the tape's first row".format(*column)
             + " (the dollar volume itself at {:.2f}, {:.2f}, {:.2f} and {:.3f} times)".format(*volume))
    assert words in flat(section("Measured performance"))
    assert "so the column is dollar volume multiplied by price" in flat(section("Measured performance"))


# ----------------------------- the corrections list --------------------------


def test_the_joined_tape_figures_in_the_corrections() -> None:
    text = flat(section("Corrections (version 0.8.0, December 2026)"))
    tape, labels = joined_as_0_7_2()
    stamps = [ts for ts, _liq, _event in tape]
    joins_back = sum(1 for a, b in zip(stamps, stamps[1:]) if b < a)
    under = sum(1 for _ts, liq, _event in tape if liq < DEFAULT_CONFIG.critical_liq_ratio * tape[0][1])
    spans = [(int(rows[-1][0]) - int(rows[0][0])) / 86400
             for rows in (read_rows(CORPUS / name / "tape.csv") for name in EVENTS)]
    shared = sum(1 for label in labels if len({event for ts, _liq, event in tape if ts == label}) > 1)
    assert joins_back == 3 == len(EVENTS) - 1
    for words in (
        f"each runs between {min(spans):.0f} and {max(spans):.0f} days",
        f"The joined tape ({len(tape):,} rows) went back in time at each of its three joins "
        f"and had {len(set(stamps)):,} distinct timestamps",
        f"which put {under:,} rows ({100 * under / len(tape):.0f}%) under the critical floor",
        "three of the four labelled moments shared their timestamp with rows of other pools",
        "the labelled hour has an alarm in 1 of 4 events (2, 3 and 4 of 4 if the alarm may be one, "
        "two and eight hours away)",
        "run `python -m memecheck sweep corpus/aggregated.csv corpus/aggregated.labels.csv`",
    ):
        assert words in text, words
    assert shared == 3
    # the same figures in the changelog and the blog post
    assert f"The joined tape ({len(tape):,} rows) went back in time at its three joins, had {len(set(stamps)):,} distinct timestamps" in FLAT_CHANGELOG
    assert f"({under:,} rows, {100 * under / len(tape):.0f}%, under the floor)" in FLAT_CHANGELOG
    assert f"each runs {min(spans):.0f} to {max(spans):.0f} days" in FLAT_CHANGELOG
    assert "each one runs for twenty-four to forty-two days" in FLAT_BLOG and (round(min(spans)), round(max(spans))) == (24, 42)
    assert "the alarm had already been on for 128 of the 132 hours before it" in FLAT_BLOG
    assert "the alarm was on for about three quarters of the rows" in FLAT_BLOG and 0.7 < under / len(tape) < 0.8


def test_the_poll_timing_in_the_corrections() -> None:
    steps = [b - a for a, b in zip(REAL_TICK_OFFSETS, REAL_TICK_OFFSETS[1:])]
    words = f"with polls arriving {min(steps):.2f} to {max(steps):.2f} seconds apart"
    assert words == "with polls arriving 5.05 to 5.64 seconds apart"
    assert words in flat(section("Corrections (version 0.8.0, December 2026)"))


def test_the_old_claims_are_quoted_only_as_corrections() -> None:
    corrections = section("Corrections (version 0.8.0, December 2026)")
    elsewhere = README.replace(corrections, "")
    for stale in ("100% event-level recall", "refuses to print", "aggregated.csv", "261",
                  "defaults to Ethereum", "hand-validated", "Mint authority: revoked\" from",
                  "10 subcommands", "twenty lines", "constant-MMR", "on-chain decoder", "on-chain reads"):
        assert stale not in elsewhere, stale
    assert len(cli._SUBCOMMANDS) == 12 and "Each of the 12 subcommands" in README
    # no verdict words about the earlier work, in any of the three documents
    for document in (README, CHANGELOG, BLOG):
        for word in ("faulty", "replayed properly", "sloppy", "fluke", "cherry-pick"):
            assert word not in document, word
    assert "The rule thresholds aren't just hand-picked" not in README
    assert "Withdrawn in v0.8.0." in CHANGELOG
    assert "Hundred percent recall on a corpus of four" not in BLOG
    assert "*Revised December 2026." in BLOG and "first reported a hundred percent recall" in FLAT_BLOG
    # the post is in the owner's voice: it says where the old figure came from and what it is now,
    # without a sentence that passes judgement (asked for on 2026-12-29)
    for blunt in ("That number was wrong", "had the numbers and the direction wrong", "not a measure of anything",
                  "cannot test the rules at all"):
        assert blunt not in FLAT_BLOG, blunt
    assert "That figure came from how the tapes were put together more than from the rules" in FLAT_BLOG
    assert "replayed one tape at a time it is one in four" in FLAT_BLOG


# ----------------------------- margin schedules ------------------------------


@pytest.fixture(scope="module")
def kraken() -> dict:
    saved = json.loads((FIXTURES / "kraken_instruments_2026-12-28.json").read_text(encoding="utf-8"))
    return {i["symbol"]: schedule_from_kraken_levels(i["marginLevels"]) for i in saved["instruments"]}


def test_the_kraken_figures_on_the_page(kraken) -> None:
    first = {symbol: schedule[0].mmr for symbol, schedule in kraken.items()}
    lowest = min(first.values())
    holders = sorted(s[3:-3] for s, m in first.items() if m == lowest)
    high = sum(m >= 0.025 for m in first.values())
    assert (lowest, holders) == (0.005, ["ETH", "SOL", "XBT"])
    text = flat(section("`plan` — position sizing / R-multiples"))
    assert (f"On {KRAKEN_SNAPSHOT_DATE} Kraken's lowest maintenance margin was {lowest * 100:g}%, and only BTC, "
            f"ETH and SOL had it. XRP started at {first['PF_XRPUSD'] * 100:g}%, and {high} of its {len(first)} "
            "perpetuals started at 2.5% or more.") in text
    assert f"a copy of those lists taken on {KRAKEN_SNAPSHOT_DATE}" in text
    assert "fourteen other large contracts" in text
    strict = kraken_table("SOMETHING-NOT-IN-THE-COPY")[0]
    shares = sum(schedule == strict for schedule in kraken.values())
    at_or_below = sum(m <= strict[0].mmr for m in first.values())
    assert (f"The strict fallback is a list {shares} contracts shared; {at_or_below} of the {len(first)} "
            f"started at or below its {strict[0].mmr * 100:g}%.") in text
    assert (shares, at_or_below) == (55, 194)
    start_at_2_5_or_5 = sum(m in (0.025, 0.05) for m in first.values())
    assert start_at_2_5_or_5 > len(first) / 2          # "most contracts start at 2.5% or 5%"
    assert "Kraken's lowest is 0.5%, XRP's is 1% and most contracts start at 2.5% or 5%" in flat(
        section("Corrections (version 0.8.0, December 2026)"))
    assert "Kraken's lowest is 0.5% and most contracts start at 2.5% or 5%" in FLAT_CHANGELOG


def test_the_other_kraken_schedules_on_the_page() -> None:
    saved = json.loads((FIXTURES / "kraken_instruments_2026-12-28.json").read_text(encoding="utf-8"))
    rows = saved["instruments"]
    carried: dict = {}
    for row in rows:
        for name in row["scheduleNames"]:
            carried[name] = carried.get(name, 0) + 1
    btc = next(row for row in rows if row["symbol"] == "PF_XBTUSD")
    europa = btc["marginSchedules"]["europa"]["retail"][0]
    default = btc["marginLevels"][0]
    text = flat(section("`plan` — position sizing / R-multiples"))
    assert ("(`europa`, `europa_crypto`, `dlt`, `dlt_onboarding`; "
            f"{min(carried.values())} to {max(carried.values())} of the {len(rows)} contracts carry each)") in text
    assert sorted(carried) == ["dlt", "dlt_onboarding", "europa", "europa_crypto"]
    assert (f"for BTC, {europa['initialMargin'] * 100:g}% initial and {europa['maintenanceMargin'] * 100:g}% "
            f"maintenance under `europa`, against {default['initialMargin'] * 100:g}% and "
            f"{default['maintenanceMargin'] * 100:g}% by default") in text
    assert "The tool does not read them." in text


def test_the_margin_paragraph_of_the_blog_post(kraken) -> None:
    btc = kraken["PF_XBTUSD"]
    assert step_for(btc, 999_999).mmr == 0.005 and step_for(btc, 5_000_000).mmr == 0.025
    assert kraken["PF_XRPUSD"][0].mmr == 0.01
    assert kraken_table("BTC")[0] == btc
    assert ("Bitcoin is at 0.5% up to a million dollars and 2.5% at five million; XRP starts at 1%; most of "
            "the smaller contracts start at 2.5% or 5% from the first dollar.") in FLAT_BLOG
    room = lambda mmr: (1 / 20 - mmr) * 100       # noqa: E731 — distance to liquidation at 20x
    assert (room(0.005), room(0.025)) == (pytest.approx(4.5), pytest.approx(2.5))
    assert "at twenty times leverage, 0.5% leaves 4.5% of room and 2.5% leaves 2.5%" in FLAT_BLOG


def test_the_spot_plan_statement() -> None:
    assert DEFAULT_SPOT_FEE_BPS == 2 * DEFAULT_POOL_FEE_BPS
    text = flat(section("`prep` — composed pre-entry workflow"))
    assert "Without `--leverage`, `--symbol` or `--funding` the plan is for a plain spot purchase" in text
    assert "finds no pool for the address at all" in text and "`INCOMPLETE` warning" in text


# ----------------------------- chains -----------------------------------------


def test_the_chains_the_page_names() -> None:
    sentence = re.search(r"`--chain` accepts (.+?)\. Without it", FLAT_README).group(1)
    names = re.findall(r"`([a-z]+)`", sentence)
    assert names == ["ethereum", "bsc", "base", "arbitrum", "polygon", "optimism", "avalanche", "solana",
                     "eth", "arb", "matic", "op", "avax", "bnb"]
    for name in names:
        assert normalise_chain(name) in set(EVM_CHAIN_IDS) | {"solana"}, name
    # the three chains the page says the contract check covers are the ones it maps to these ids
    assert [EVM_CHAIN_IDS[c] for c in ("ethereum", "bsc", "base")] == [1, 56, 8453]
    assert "BNB Smart Chain and Base. honeypot.is answers for those three chains only" in flat(
        section("Supported DEX chains"))


# ----------------------------- the watch sample ------------------------------


def test_the_watch_sample_reads_as_the_text_says() -> None:
    (block,) = fenced(section("`watch` sample output"))
    rows = [line.split("│") for line in block.splitlines() if re.match(r"\s+\d+ │", line)]
    assert [int(r[0]) for r in rows] == list(range(1, 15))
    filled = lambda col: next(int(r[0]) for r in rows if "·" not in r[col])      # noqa: E731
    assert (filled(4), filled(5)) == (3, 13)
    assert all("·" in r[6] for r in rows)                       # 70 seconds: no 5-minute figure yet
    text = flat(section("`watch` sample output"))
    assert "The 10-second column fills at the third tick" in text and "(tick 13 here)" in text
    assert "--max-ticks 14" in text and "ALERT" not in block
    # the one move in it, and how long each column shows it
    cell = lambda r, col: r[col].strip()                                         # noqa: E731
    moved = [int(r[0]) for r in rows if cell(r, 3) != "+0.00%"]
    assert moved == list(range(10, 15)) and {cell(r, 3) for r in rows[9:]} == {"-0.60%"}
    assert (cell(rows[8], 2), cell(rows[9], 2)) == ("$0.109200", "$0.108000")
    assert "At the tenth reading the pool's depth fell by 0.6% (the price went from $0.1092 to $0.1080)" in text
    assert [int(r[0]) for r in rows if cell(r, 4) not in ("·", "+0.00%")] == [10, 11]
    assert [int(r[0]) for r in rows if cell(r, 5) not in ("·", "+0.00%")] == [13, 14]
    assert "on the tick it happens and on the next one, then leaves it" in text


# ----------------------------- links and commands ----------------------------


def slug(heading: str) -> str:
    cleaned = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return cleaned.replace(" ", "-")


def test_every_internal_link_has_its_heading() -> None:
    headings = {slug(h) for h in re.findall(r"^#+ (.+?)\s*$", README, re.M)}
    targets = re.findall(r"\]\(#([^)]+)\)", README)
    assert len(targets) >= 6
    for target in targets:
        assert target in headings, target
    # a link broken by a line break between its text and its target renders as plain text
    assert not re.search(r"\]\s*\n\s*\(#", README)


def test_every_file_the_page_links_to_exists() -> None:
    targets = [t for t in re.findall(r"\]\(([^)#\s]+)\)", README) if "://" not in t]
    assert targets
    for target in targets:
        assert (ROOT / target).exists(), target


def test_every_command_on_the_page_is_accepted_by_the_parser() -> None:
    parser = cli._build_parser()
    checked = 0
    for block in fenced(README, "bash"):
        for line in block.replace("\\\n", " ").splitlines():
            line = line.split(" #")[0].strip()
            words = re.sub(r"^python3? -m memecheck", "memecheck", line)
            if not words.startswith("memecheck"):
                continue
            words = re.sub(r"<[A-Z_]+>", "ADDR", words)
            argv = cli._prepend_implicit_subcommand(shlex.split(words)[1:])
            if not argv or argv == ["--help"] or argv[-1] == "--help":
                continue
            parser.parse_args(argv)          # SystemExit(2) here is a command that does not exist
            checked += 1
    assert checked >= 50


# ----------------------------- version and counts ----------------------------


def test_the_version_is_the_top_changelog_entry() -> None:
    version = re.search(r'^version = "(.+?)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M).group(1)
    top = re.search(r"^## v(\S+)", CHANGELOG, re.M).group(1)
    assert version == top == "0.8.0"
    assert "(version 0.8.0, December 2026)" in README


def test_the_note_about_pypi_goes_when_the_release_does() -> None:
    """The page says, in two places, that pip still gives 0.7.2. That is true exactly as
    long as the changelog says 0.8.0 is not yet released; the three have to change together."""
    unreleased = "## v0.8.0 — not yet released" in CHANGELOG
    assert ("`pip install memecheck` still gives 0.7.2 until it is released" in FLAT_README) is unreleased
    assert ("Until 0.8.0 is released there, this command installs 0.7.2" in flat(section("Quickstart"))) is unreleased


def test_the_test_count_in_the_changelog(request) -> None:
    collected = request.session.testscollected
    if collected < 400:
        pytest.skip("only part of the suite was collected")
    assert f"269 → {collected} tests." in FLAT_CHANGELOG



# ----------------------------- statements added with the second review -------


def test_the_chains_paragraph_is_what_the_scanner_does(monkeypatch) -> None:
    text = flat(section("Supported DEX chains"))
    assert "**Arbitrum, Polygon, Optimism, Avalanche**: the market checks only." in text
    assert [EVM_CHAIN_IDS[c] for c in ("arbitrum", "polygon", "optimism", "avalanche")] == [42161, 137, 10, 43114]
    assert "honeypot.is is asked about the same address on Ethereum, and the output says so" in text
    assert "A trap found there counts as a flag" in text and "A pass there clears nothing" in text
    assert "pulsechain" not in EVM_CHAIN_IDS                 # the chain the page gives as its example
    # what the page says, done: a pool on PulseChain, honeypot.is asked about chain 1
    asked = []
    pool = {"chainId": "pulsechain", "dexId": "pulsex", "baseToken": {"symbol": "T"}, "quoteToken": {"symbol": "Q"},
            "priceUsd": "1", "priceNative": "0.01", "liquidity": {"usd": 90_000.0}, "volume": {"h24": 40_000.0},
            "txns": {"h24": {"buys": 50, "sells": 50}}, "marketCap": 900_000.0, "pairCreatedAt": 1_700_000_000_000}
    monkeypatch.setattr(memecheck.scanner.runner, "fetch_dex_pairs", lambda a, c=None: (pool, [pool], None))
    passing = {"honeypotResult": {"isHoneypot": False}, "simulationSuccess": True,
               "simulationResult": {"buyTax": 0, "sellTax": 0}, "contractCode": {"openSource": True}}
    monkeypatch.setattr(memecheck.scanner.runner, "fetch_honeypot", lambda a, cid: asked.append(cid) or passing)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result, code = memecheck.run_token("0x" + "1" * 40)
    assert asked == [1] and code == 3 and result["verdict"].startswith("INCOMPLETE")
    assert "honeypot.is / Ethereum, asked in place of pulsechain" in out.getvalue()


def test_how_an_answer_that_is_not_what_it_should_be_is_read() -> None:
    from memecheck.common.analyzers import analyze_dexscreener, analyze_honeypot
    from memecheck.common.format import HUGE, measure

    text = flat(section("When an answer is not what it should be"))
    pool = lambda **over: {"chainId": "base", "liquidity": {"usd": 90_000.0}, "volume": {"h24": 40_000.0},      # noqa: E731
                           "txns": {"h24": {"buys": 50, "sells": 50}}, "marketCap": 900_000.0,
                           "pairCreatedAt": 1_700_000_000_000, **over}
    # text where a number belongs: not reported, no flag, listed
    odd = pool(liquidity={"usd": "deep"})
    flags, _notes, metrics = analyze_dexscreener(odd, [odd])
    assert flags == [] and "liquidity size (no pool reports a figure)" in metrics["not_checked"]
    assert '"not reported". No flag is raised on it, and the check is listed under `NOT CHECKED`' in text
    # a figure too large to hold
    assert measure("1e999") == HUGE and "a figure too large to hold (`1e999`) is read as a huge figure" in text
    # true where a figure belongs
    odd = pool(liquidity={"usd": True})
    flags, _notes, metrics = analyze_dexscreener(odd, [odd])
    assert any(f.startswith("Thin liquidity ($1.00)") for f in flags)
    assert any("given as true/false" in item for item in metrics["not_checked"])
    assert "`true` or `false` where a figure belongs is read as 1 or 0" in text and "also listed under `NOT CHECKED`" in text
    # the text "false" in the verdict field
    answer = {"honeypotResult": {"isHoneypot": "false"}, "simulationSuccess": True,
              "simulationResult": {"buyTax": 0, "sellTax": 0}, "contractCode": {"openSource": True}}
    assert analyze_honeypot(answer)[2]["is_honeypot"] is True
    assert "The text `\"false\"` in honeypot.is's verdict field is therefore a honeypot, as it was in 0.7.2" in text
    assert (ROOT / "scripts" / "compare_with_0_7_2.py").is_file() and "`scripts/compare_with_0_7_2.py`" in text
    # whole numbers added exactly; a dollar figure beyond any market
    from memecheck.common.analyzers import _BEYOND_ANY_MARKET
    from memecheck.common.format import total

    assert total([10 ** 400, -(10 ** 400), 7]) == 7
    assert "Whole numbers stay whole, so counts of plus and minus 10^400 in two pools cancel and leave the real ones" in text
    # a liquidity that is not a number: the pools in the order 0.7.2's sort key gave
    from memecheck.common.sources import _liq_of

    def key_of_0_7_2(p: dict) -> object:
        return (p.get("liquidity") or {}).get("usd", 0) or 0

    nan = float("nan")
    for figures in ([nan, 5.0], [1.0, nan, 2.0, 3.0], [3.0, nan, 5.0], [nan, 1.0, 2.0], [2.0, 9.0, nan, 4.0, nan, 7.0]):
        listed = [pool(liquidity={"usd": figure}, pairAddress=f"pool{k}") for k, figure in enumerate(figures)]
        order = [p["pairAddress"] for p in sorted(listed, key=_liq_of, reverse=True)]
        assert order == [p["pairAddress"] for p in sorted(listed, key=key_of_0_7_2, reverse=True)], figures
    as_zero = sorted([pool(liquidity={"usd": nan}, pairAddress="first"), pool(liquidity={"usd": 5.0}, pairAddress="second")],
                     key=lambda p: _liq_of(p) if _liq_of(p) == _liq_of(p) else 0.0, reverse=True)
    assert [p["pairAddress"] for p in as_zero] == ["second", "first"]          # what reading it as zero did
    assert ("A liquidity that is not a number is left as it is, so the pools come out in the order 0.7.2 put them "
            "in; read as zero it would send that pool to the end") in text
    # a dollar figure beyond any market, in any of the four fields, above or below zero
    assert _BEYOND_ANY_MARKET == 1e15
    assert ("A liquidity, volume, market-cap or fully-diluted figure of 10^15 dollars or more, above or below zero, "
            "is not one any market has") in text
    assert "so a scan in which a pool reports one does not come out clean" in text
    for field in ({"liquidity": {"usd": 1e15}}, {"liquidity": {"usd": -1e15}}, {"volume": {"h24": 1e15}},
                  {"marketCap": -2e15}, {"fdv": 1e16}):
        odd = pool(**field)
        open_checks = analyze_dexscreener(odd, [odd, pool()])[2]["not_checked"]
        assert any("not one a market has" in item for item in open_checks), field
        assert verdict_mod.make_verdict([], None, open_checks).startswith("INCOMPLETE"), field
    fine = pool(liquidity={"usd": 9.9e14})
    assert not any("not one a market has" in item for item in analyze_dexscreener(fine, [fine])[2]["not_checked"])


def test_the_named_kraken_schedules_against_the_default_ones() -> None:
    saved = json.loads((FIXTURES / "kraken_instruments_2026-12-28.json").read_text(encoding="utf-8"))
    relations: dict = {}
    for row in saved["instruments"]:
        for name, code in row.get("namedVsDefault", {}).items():
            for cls, mark in zip(("retail", "professional"), code):
                relations.setdefault((name, cls), []).append(mark)
    assert not any("l" in marks for marks in relations.values())                # none laxer, at any size
    same = {key: marks.count("=") for key, marks in relations.items() if "=" in marks}
    assert same == {("dlt", "professional"): 137, ("dlt_onboarding", "professional"): 137}
    assert len(relations[("dlt", "professional")]) == len(relations[("dlt_onboarding", "professional")]) == 140
    text = flat(section("`plan` — position sizing / R-multiples"))
    assert "None of them was laxer than the default list at any size, and most are stricter" in text
    assert ("(The professional lists of `dlt` and `dlt_onboarding` equalled the default for 137 of the 140 "
            "contracts that carry them.)") in text
    # BTC's own lists are kept whole in the fixture: the marks agree with them
    btc = next(row for row in saved["instruments"] if row["symbol"] == "PF_XBTUSD")
    plain = lambda levels: [(l["numNonContractUnits"], l["initialMargin"], l["maintenanceMargin"]) for l in levels]   # noqa: E731
    for name, schedule in btc["marginSchedules"].items():
        for cls, mark in zip(("retail", "professional"), btc["namedVsDefault"][name]):
            assert (plain(schedule[cls]) == plain(btc["marginLevels"])) is (mark == "=")


def test_the_bybit_and_deribit_statements() -> None:
    from memecheck.common.mmr_tiers import PLACEHOLDER_VENUES, lookup_mmr_tier

    bybit = json.loads((FIXTURES / "bybit_risk_limit_btcusdt_2026-12-28.json").read_text(encoding="utf-8"))
    tiers = bybit["answer"]["result"]["list"]
    first, second = tiers[0], tiers[1]
    assert bybit["fetched_at"].startswith("2026-12-28") and len(tiers) == 35
    assert (first["riskLimitValue"], first["maintenanceMargin"]) == ("300000", "0.0033")
    assert (second["riskLimitValue"], second["maintenanceMargin"]) == ("2000000", "0.005")
    assert PLACEHOLDER_VENUES == ("bybit", "deribit")
    here = lookup_mmr_tier("bybit", "BTC", 100_000.0)
    assert (here.mmr, here.max_notional_usd) == (0.004, 2_000_000) and lookup_mmr_tier("bybit", "BTC", 1_900_000.0).mmr == 0.004
    text = flat(section("`plan` — position sizing / R-multiples"))
    assert ("Bybit's own list for the BTCUSDT perpetual had 35 steps on 2026-12-28, starting at 0.33% up to "
            "$300,000 and 0.5% up to $2,000,000; the `bybit` table here has 0.4% up to $2,000,000.") in text
    deribit = json.loads((FIXTURES / "deribit_instrument_btc_perpetual_2026-12-28.json").read_text(encoding="utf-8"))
    record = deribit["answer"]["result"]
    assert record["instrument_name"] == "BTC-PERPETUAL" and record["max_leverage"] == 50
    assert sorted(key for key in record if "leverage" in key) == ["max_leverage", "max_non_default_leverage"]
    assert not any("tier" in key or "maintenance" in key or "margin" in key for key in record)
    tables = {key: value for key, value in record.items() if isinstance(value, (list, dict))}
    assert tables == {"tick_size_steps": []}                 # the one list in it is about prices, and empty
    assert "Deribit's public record for BTC-PERPETUAL carries a maximum leverage and no table of margin by size" in text


def test_the_lp_statement_about_bonk() -> None:
    """ "For BONK on 2026-12-28 that pool was 100% locked while 38% of the token's pooled
    liquidity was", and the weighted figure is the one RugCheck's own summary carries."""
    from memecheck.common.analyzers import analyze_rugcheck, deepest_pool_locked_pct, lp_locked_pct

    saved = json.loads((FIXTURES / "rugcheck_lp_bonk_2026-12-28.json").read_text(encoding="utf-8"))
    report = {"markets": [{"lp": {"lpLockedUSD": locked, "baseUSD": base, "quoteUSD": quote, "lpLockedPct": stated}}
                          for locked, base, quote, stated in saved["markets"]]}
    weighted, counted = lp_locked_pct(report)
    assert counted == len(saved["markets"]) == 1286
    assert weighted == pytest.approx(saved["summary_lpLockedPct"], abs=1e-9)         # RugCheck's own summary figure
    assert deepest_pool_locked_pct(report) == 100 and round(weighted) == 38
    assert ("For BONK on 2026-12-28 that pool was 100% locked while 38% of the token's pooled liquidity was."
            ) in flat(section("Corrections (version 0.8.0, December 2026)"))
    assert "which is the figure RugCheck's own summary carries" in FLAT_README
    flags = analyze_rugcheck({**report, "mintAuthority": None, "freezeAuthority": None, "topHolders": [{"pct": 1.0}]})[0]
    assert flags == ["Only 38.3% of LP locked — the rest can be pulled."]
    pooled = sum(base + quote for _locked, base, quote, _stated in saved["markets"])
    assert pooled == pytest.approx(saved["totalMarketLiquidity"], rel=1e-12)          # what `totalMarketLiquidity` is


def test_the_pump_fun_statement() -> None:
    saved = json.loads((FIXTURES / "pumpfun_liquidity_2026-12-28.json").read_text(encoding="utf-8"))
    tokens = saved["tokens"]
    assert len(tokens) == 8 and saved["fetched_at"].startswith("2026-12-28")
    assert all(pool["dexId"] == "pumpfun" and pool["liquidity"] is None
               for token in tokens for pool in token["dexscreener_pairs"])
    assert all([m["marketType"] for m in token["rugcheck_markets"]] == ["pump_fun"] for token in tokens)
    figures = sorted(token["rugcheck_totalMarketLiquidity"] for token in tokens)
    assert (int(figures[0]), int(figures[-1])) == (1373, 3590)
    assert all(figure < verdict_mod.THIN_LIQ_USD for figure in figures)               # each would be flagged as thin
    assert ("eight pump.fun tokens recorded on 2026-12-28 had between $1,373 and $3,590 there and no DexScreener "
            "figure") in flat(section("Operational caveats"))
    assert "a Solana token is checked on RugCheck's figure for the pools it lists" in FLAT_README


def test_the_floor_rows_and_the_repeated_hour_in_the_tapes() -> None:
    on_floor, repeated = {}, {}
    for event in EVENTS:
        rows = read_rows(CORPUS / event / "tape.csv")            # the data rows, without the header
        on_floor[event] = sum(1 for row in rows if float(row[1]) == 0.01)
        repeated[event] = [i + 1 for i in range(1, len(rows)) if rows[i] == rows[i - 1]]
    assert on_floor == {"0x12d44f8b4d": 0, "0x76a411f14a": 0, "0xc0023e813a": 213, "Ak7hDCxDSocD": 10}
    assert repeated == {"0x12d44f8b4d": [], "0x76a411f14a": [], "0xc0023e813a": [5], "Ak7hDCxDSocD": []}
    text = flat(section("Measured performance"))
    assert "223 rows (213 of the ODIC tape, 10 of the SOLANGELES tape) sit on a one-cent floor" in text
    assert "The ODIC tape also holds one hour twice (rows 4 and 5, identical)" in text
    from memecheck.common import corpus
    assert "213 rows of one tape and 10 of another sit on that floor" in flat(corpus.__doc__)


def test_what_the_page_says_about_calc_and_the_senders() -> None:
    import inspect

    from memecheck.common.liquidation import DEFAULT_MAINT_MARGIN, liquidated_at_once
    from memecheck.monitor.action import alert

    assert DEFAULT_MAINT_MARGIN == 0.005 and liquidated_at_once(200) and not liquidated_at_once(199)
    text = flat(section("`calc` — liquidation-price calculator"))
    assert "is not above $mm$ (from 200x at the default)" in text
    assert "`calc` says that instead of printing a price" in text
    assert inspect.signature(alert._post).parameters["timeout"].default == 10
    assert "POST uses a 10-second timeout" in flat(section("How the alert dispatcher fans out"))
    assert "Raydium decoder" not in README and "live-verified" not in README


def test_what_the_page_says_of_options_and_numbers_that_cannot_be_used() -> None:
    import argparse
    import math

    from memecheck.common.position import compute_plan

    def options(**over) -> argparse.Namespace:
        base = dict(liq=None, lev=None, buy_size=None, max_slippage=5.0, fee_bps=None)
        base.update(over)
        return argparse.Namespace(**base)

    assert cli._scan_option_problems(options()) == []
    for odd in (dict(buy_size=0.0), dict(liq=1.0), dict(fee_bps=10000)):
        assert len(cli._scan_option_problems(options(**odd))) == 1, odd
    assert ("An option value the scan cannot use (a `--buy-size` of zero, `--liq` without `--lev`, a `--fee-bps` of "
            "10000) does not stop it. The token is scanned, one line on stderr says which option was left out, the "
            "JSON carries it as `options_not_used`, and the exit code is 3 unless the scan itself says 1 or 2.") in FLAT_README
    assert ("`--buy-size`, `--max-slippage`, `--fee-bps`, `--liq` and `--lev` are checked. A value that cannot be "
            "used does not stop the scan") in FLAT_CHANGELOG
    # an entry equal to the stop gives no purchase size at all
    numbers = argparse.Namespace(account=1000.0, risk=1.0, entry=1.0, stop=1.0)
    assert math.isnan(cli._asked_size(numbers))
    assert ("Where the numbers give no size at all (an entry equal to the stop), the price impact is listed under "
            "`NOT CHECKED`.") in FLAT_README
    # an account of 1e308 can be planned with; all of it at risk cannot
    plan = compute_plan(account_usd=1e308, risk_pct=1.0, entry_price=1.0, stop_price=0.9)
    assert math.isfinite(plan.position_notional_usd)
    with pytest.raises(ValueError, match="beyond what can be planned with"):
        compute_plan(account_usd=1e308, risk_pct=100.0, entry_price=1.0, stop_price=0.9)
    assert "(an account of 1e308 with all of it at risk)" in FLAT_README
    # what 0.7.2 planned with, as the changelog now says it
    assert ("0.7.2 planned with a stop on either side of the entry, a negative leverage and `nan`, and reached the "
            "verdict with each.") in FLAT_CHANGELOG
    # the four things outside the rule, as a list of four
    assert "Four things are outside that rule, on purpose:" in FLAT_README
    held = section("Corrections (version 0.8.0, December 2026)")
    between = held[held.index("rule, on purpose:"):held.index("`scripts/compare_with_0_7_2.py` runs this version")]
    listed = [line for line in between.splitlines() if line.startswith("- ")]
    assert len(listed) == 4
    assert [line.split()[1] for line in listed] == ["The", "A", "`--chain`", "`watch`"]
