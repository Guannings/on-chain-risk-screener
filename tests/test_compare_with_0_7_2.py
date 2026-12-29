"""The correction is held to one rule: never milder than 0.7.2.

`scripts/compare_with_0_7_2.py` runs both versions on the same generated inputs.
Here it is run against the code of the v0.7.2 tag, taken from this repository's
own history, at a size that keeps the suite quick. Where there is no git history
(an sdist, a shallow CI checkout) that test is skipped; the CI job `compare`
runs the script at full size.
"""

from __future__ import annotations

import collections
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "compare_with_0_7_2.py"

_spec = importlib.util.spec_from_file_location("compare_with_0_7_2", SCRIPT)
assert _spec is not None and _spec.loader is not None
compare = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(compare)


@pytest.fixture(scope="module")
def code_of_0_7_2(tmp_path_factory) -> Path:
    try:
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", "v0.7.2", "memecheck"],
                                 capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git is not available")
    if archive.returncode != 0 or not archive.stdout:
        pytest.skip("the v0.7.2 tag is not in this checkout")
    folder = tmp_path_factory.mktemp("v072")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        try:
            tar.extractall(folder, filter="data")
        except TypeError:                       # Python before 3.12 has no extraction filters
            tar.extractall(folder)
    assert (folder / "memecheck" / "scanner" / "runner.py").is_file()
    return folder


@pytest.fixture(scope="module")
def default_run(code_of_0_7_2: Path) -> tuple[int, str]:
    """The comparison at its default size (20,000 answers and pool lists, 5,000 prep runs, ticker
    sequences and cex-prep runs, 6,000 end-to-end runs, 4,000 sequences of pool polls, 2,000 tapes
    with and without channels that are down), run once."""
    done = subprocess.run([sys.executable, str(SCRIPT), "--old", str(code_of_0_7_2)],
                          capture_output=True, text=True, timeout=600)
    return done.returncode, done.stdout


def table_of(out: str) -> dict[str, list[int]]:
    rows = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 8 and all(part.isdigit() for part in parts[-7:]):
            rows[" ".join(parts[:-7])] = [int(part) for part in parts[-7:]]
    return rows


def test_nothing_0_7_2_flagged_or_refused_is_flagged_or_refused_less_now(default_run) -> None:
    code, out = default_run
    assert code == 0
    assert "flagged or refused less than under 0.7.2: 0" in out
    assert "ticks on which the rules say less than under 0.7.2: 0" in out
    # two lines for the rules and two for delivery with channels down
    assert out.count("LATER NOW 0, NEVER NOW 0") == 4 and "MILDER NOW" not in out and "FEWER FLAGS" not in out
    assert "ANOTHER POOL OR ORDER NOW: 0" in out and "LESS NOW: 0" in out and "LESS NOW (" not in out
    assert "SEQUENCES THAT SAY LESS NOW: 0" in out and "LESS IN CEX PREP NOW: 0" in out
    assert "LESS END TO END NOW: 0" in out and "(NOT THROUGH BY THEN: 0)" in out
    assert "LATER OR NEVER NOW OTHERWISE: 0" in out
    assert out.rstrip().endswith("NEVER MILDER than 0.7.2 on these inputs.")


def test_the_figures_on_the_page_are_the_ones_the_comparison_prints(default_run) -> None:
    """Columns: HONEYPOT, HARD PASS, RISKY, INCOMPLETE, NO DATA, clean, traceback."""
    _code, out = default_run
    rows = table_of(out)
    assert rows == {
        "HONEYPOT": [1187, 0, 0, 0, 0, 0, 0],
        "HARD PASS": [0, 4861, 0, 0, 0, 0, 0],
        "RISKY": [0, 559, 5378, 0, 0, 0, 0],
        "clean": [0, 0, 96, 179, 178, 68, 0],
        "traceback": [457, 3852, 2968, 147, 60, 10, 0],
    }
    flagged = sum(rows["HONEYPOT"]) + sum(rows["HARD PASS"]) + sum(rows["RISKY"])
    assert (flagged, sum(rows["RISKY"]), sum(rows["clean"]), sum(rows["traceback"])) == (11_985, 5_937, 521, 7_494)
    assert sum(sum(row) for row in rows.values()) == 20_000
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    changelog = " ".join((ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split())
    assert ("On its default 20,000 answers, 0.7.2 flagged 11,985 (1,187 `HONEYPOT`, 4,861 `HARD PASS`, 5,937 "
            "`RISKY`). None of them has a lower verdict or fewer flags now; 559 of the `RISKY` ones are `HARD PASS`. "
            "Of the 521 it called clean, 68 still are; the others are `RISKY` (96), `INCOMPLETE` (179) or `NO DATA` "
            "(178). On the remaining 7,494, 0.7.2 ended in a traceback and gave no verdict; this version gives one "
            "for each, and for 10 of them it is the clean one") in readme
    assert "SCANS: 20000 generated answers." in out and "MONITOR RULES: 2000 tapes, 288980 ticks." in out
    assert "an alert or more: same tick 940, earlier now 112, now only 86, neither 862, LATER NOW 0, NEVER NOW 0" in out
    assert ("On its default 2,000 tapes (288,980 ticks) the rules never say less on any tick than they did: an alert "
            "comes on the same tick in 940 tapes, earlier in 112, and in 86 where 0.7.2 raised none.") in readme
    assert "three in four of them with one or more fields replaced" in readme
    assert "python scripts/compare_with_0_7_2.py --old /tmp/v072" in readme
    assert "11,985 answers that 0.7.2 flagged" in changelog and "288,980 ticks" in changelog


def test_the_figures_of_the_other_comparisons(default_run) -> None:
    """Which pool is scanned, what `prep` reports, the command line end to end, when channels that
    were down get their alert, how `watch` reads a poll, what `cex-watch` says of odd tickers and
    what `cex-prep` reports: the lines the script prints and the sentences on the page."""
    _code, out = default_run
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    changelog = " ".join((ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split())
    assert "POOLS: 20000 lists of pools" in out
    assert ("same pool first, same chain, same order: 18173; 0.7.2 ended in a traceback: 1827 "
            "(no prior choice to compare); ANOTHER POOL OR ORDER NOW: 0") in out
    assert ("Of 20,000 lists of pools, 0.7.2 chose a pool in 18,173 (the others ended in a traceback), and in all "
            "of them this version scans the same pool on the same chain, with the pools in the same order.") in readme
    assert "PREP: 5000 runs" in out
    assert ("a refusal still exit code 2: 2692; 0.7.2 ended in a traceback: 2308 "
            "(no prior verdict to compare); LESS NOW: 0") in out
    assert ("Of 5,000 `prep` runs, in text and in JSON, 0.7.2 reached a verdict in 2,692; in each of those the "
            "verdict now is the same or a stronger one, with no fewer flags, no plan is printed where 0.7.2 printed "
            "none, and a refusal is still exit code 2.") in readme
    assert "END TO END: 6000 runs of `scan` and `prep` with only the HTTP request replaced." in out
    assert "compared: figures 2355, gecko 1087, chains 1028, options 1182" in out
    assert ("verdict and flags as before or stronger: 5652; 0.7.2 ended in a traceback: 348 "
            "(no prior verdict to compare); LESS END TO END NOW: 0") in out
    assert ("Of 6,000 runs of `scan` and `prep` end to end (figures at the edge of what a float holds, the "
            "GeckoTerminal fallback, pools on several chains, option values `scan` cannot use), 0.7.2 reached a "
            "verdict in 5,652, and each of those holds in the same way.") in readme
    assert "ALERT DELIVERY: 2000 tapes, with two channels" in out
    assert "an alert or more: same tick 1109, earlier now 1115, now only 667, neither 1109, LATER NOW 0, NEVER NOW 0" in out
    assert "EXECUTE: same tick 860, earlier now 1046, now only 869, neither 1225, LATER NOW 0, NEVER NOW 0" in out
    assert "messages 0.7.2 got through to a channel: 65823;" in out
    assert ("On 2,000 tapes with two channels that are each down for parts of the run, 0.7.2 got 65,823 messages "
            "through; for every one of them this version had the same alert, or a stronger one, through to that "
            "channel by then.") in readme
    assert "WATCH READINGS: 4000 sequences of 14 pool polls" in out
    assert ("first alert and first EXECUTE: the same poll 855, earlier or only now 299, no alert in either 2084; "
            "0.7.2 ended in a traceback: 714") in out
    assert ("after 0.7.2 took a liquidity of infinity for a reading (on purpose): 48; "
            "LATER OR NEVER NOW OTHERWISE: 0") in out
    assert 855 + 299 + 2084 + 714 + 48 == 4000
    assert ("Of 4,000 sequences of pool polls with odd figures, 0.7.2 ended in a traceback in 714; in 48 of the "
            "others its alert came after it had taken a liquidity of infinity for a reading, which is the "
            "difference named above, and in none of the rest is this version's first alert later.") in readme
    assert "EXCHANGE WATCH: 5000 sequences of three tickers, 15000 polls compared, rule by rule." in out
    assert "rules that fired in 0.7.2: 4374, of them firing on the same poll now: 4374" in out
    assert ("Of the 4,374 times a rule fired in 0.7.2 on 15,000 polls of exchange tickers, it fires on the same "
            "poll now each time.") in readme
    assert "CEX PREP: 5000 runs" in out
    assert ("a refusal still exit code 2: 4703; 0.7.2 ended in a traceback: 297 "
            "(no prior verdict to compare); LESS IN CEX PREP NOW: 0") in out
    assert ("Of 5,000 `cex-prep` runs, 0.7.2 reached a verdict in 4,703; each of those has the same verdict or a "
            "stronger one now, with no fewer flags, and a `HARD PASS` is still exit code 2.") in readme
    assert ("which pool is scanned (20,000 lists of pools), the verdict `prep` reports (5,000 runs), whole runs of "
            "`scan` and `prep` with only the HTTP request replaced (6,000), when channels that were down get an "
            "alert (2,000 tapes), how `watch` reads a poll (4,000 sequences), what `cex-watch` says of odd tickers "
            "(15,000 polls) and the verdict `cex-prep` reports (5,000 runs)") in changelog
    # the four things that are outside the rule, in both documents
    assert "Four things are outside that rule, on purpose:" in readme and "Four things are outside the rule on purpose" in changelog


def test_what_the_calculator_of_0_7_2_printed_at_250x(code_of_0_7_2: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); from memecheck.cli import main; main(['calc', '--liq', '100', '--lev', '250'])",
         str(code_of_0_7_2)], capture_output=True, text=True, timeout=60)
    assert "LONG  @ 250.0x  ->  liq price 100.1  (a 0.1% adverse move wipes you)" in done.stdout
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    assert ("`calc --liq 100 --lev 250` printed a long's liquidation price of 100.1, above its entry, as \"a 0.1% "
            "adverse move wipes you\"") in readme


def test_a_version_compared_with_itself_differs_nowhere(capsys) -> None:
    assert compare.main(["--old", str(ROOT), "--new", str(ROOT), "--cases", "400", "--tapes", "40", "--pools", "300",
                         "--preps", "200", "--outages", "40", "--tickers", "200", "--cex-preps", "200",
                         "--e2e", "300", "--polls", "200"]) == 0
    out = capsys.readouterr().out
    assert "flagged or refused less than under 0.7.2: 0" in out
    assert out.count("earlier now 0, now only 0") == 4 and out.count("LATER NOW 0, NEVER NOW 0") == 4
    assert "same pool first, same chain, same order: 300; 0.7.2 ended in a traceback: 0" in out
    assert "a refusal still exit code 2: 200; 0.7.2 ended in a traceback: 0" in out
    assert "SEQUENCES THAT SAY LESS NOW: 0" in out and out.rstrip().endswith("NEVER MILDER than 0.7.2 on these inputs.")
    assert "a refusal still exit code 2: 200; 0.7.2 ended in a traceback: 0 (no prior verdict to compare); LESS IN CEX" in out
    assert "verdict and flags as before or stronger: 300; 0.7.2 ended in a traceback: 0" in out
    assert "(NOT THROUGH BY THEN: 0)" in out and "earlier or only now 0," in out
    assert "(on purpose): 0; LATER OR NEVER NOW OTHERWISE: 0" in out


def test_the_generated_inputs_are_the_same_every_time() -> None:
    for i in (0, 7, 311):
        assert repr(compare.scan_case("s", i)) == repr(compare.scan_case("s", i))
        assert compare.tape("s", i) == compare.tape("s", i)
    assert repr(compare.scan_case("s", 1)) != repr(compare.scan_case("t", 1))
    kinds = {compare.tape("s", i)[0] for i in range(200)}
    assert kinds == {"calm", "step", "steps", "bleed", "bump_then_fall", "v", "noisy_bleed", "staircase", "pull"}
    spoiled = sum(bool(compare.scan_case("s", i)["changed"]) for i in range(400))
    assert 250 < spoiled < 350                  # about three in four answers carry something that does not belong
    for i in (0, 7, 311):
        assert repr(compare.pools_case("s", i)) == repr(compare.pools_case("s", i))
        assert repr(compare.prep_numbers("s", i)) == repr(compare.prep_numbers("s", i))
        assert repr(compare.ticker_case("s", i)) == repr(compare.ticker_case("s", i))
        assert repr(compare.cex_prep_ticker("s", i)) == repr(compare.cex_prep_ticker("s", i))
        assert compare.outage_case("s", i) == compare.outage_case("s", i)
        assert repr(compare.e2e_case("s", i)) == repr(compare.e2e_case("s", i))
        assert repr(compare.polls_case("s", i)) == repr(compare.polls_case("s", i))
        assert compare.run_style("s", i) == compare.run_style("s", i)
    chains = [{pair["chainId"] for pair in compare.pools_case("s", i)} for i in range(300)]
    assert {len(found) for found in chains} == {1, 2, 3}        # the choice of chain has something to choose from
    plain = sum(1 for i in range(400) if all(compare.prep_numbers("s", i)[key] is None for key in ("leverage", "funding")))
    assert 150 < plain < 300                    # nearly half are a plain `prep`, the spot purchase
    readings, down = compare.outage_case("s", 3)
    assert set(down) == {"push", "second"} and all(0 <= start < len(readings) and length >= 1
                                                   for stretches in down.values() for start, length in stretches)
    # what the new sections are for has to be among what they generate
    kinds = collections.Counter(compare.e2e_case("s", i)["kind"] for i in range(600))
    assert set(kinds) == {"figures", "gecko", "chains", "options"} and min(kinds.values()) > 60
    extras = [" ".join(compare.e2e_case("s", i)["argv"][2:]) for i in range(600)]
    assert any("--buy-size 0" in extra for extra in extras) and any("--liq 1 --lev 0" in extra for extra in extras)
    tables = [json.dumps(compare.e2e_case("s", i)["table"]) for i in range(600)]
    assert any("1e-310" in table for table in tables) and any("9007199254740992" in table for table in tables)
    assert any('"sells": ""' in table for table in tables) and any('"buys": null' in table for table in tables)
    several_falls = sum(1 for i in range(200) if len(compare.outage_case("s", i)[0]) and compare.tape("s", i)[1] != compare.outage_case("s", i)[0])
    assert 60 < several_falls < 140                 # about half the outage tapes have several separate falls
    sides = collections.Counter(compare.ticker_case("s", i)[1] for i in range(400))
    assert set(sides) == {None, "long", "short"}
    styles = collections.Counter(compare.run_style("s", i) for i in range(600))
    assert styles[(False, False)] > 250 and styles[(True, False)] > 150 and styles[(False, True)] + styles[(True, True)] > 30
    odd_polls = json.dumps([compare.polls_case("s", i) for i in range(300)])
    assert "Infinity" in odd_polls and "-0.5" in odd_polls and '"1e999"' in odd_polls


ONLY = {"--cases": "0", "--pools": "0", "--preps": "0", "--e2e": "0", "--tapes": "0", "--outages": "0",
        "--polls": "0", "--tickers": "0", "--cex-preps": "0"}


@pytest.mark.parametrize("file, line, milder_line, section, size, says, gone", [
    # the honeypot verdict read from the JSON boolean `true` only
    ("common/analyzers.py", "    trapped = bool(is_honeypot)\n", "    trapped = is_honeypot is True\n",
     "--cases", "1500", "MILDER NOW: HONEYPOT -> ", "flagged or refused less than under 0.7.2: 0"),
    # a liquidity that is not a number put last, which is what sent a scan to another chain
    ("common/sources.py", "        return figure or 0\n", "        return raw_measure(figure) or 0.0\n",
     "--pools", "1000", "ANOTHER POOL OR ORDER NOW: ", "ANOTHER POOL OR ORDER NOW: 0"),
    # no purchase simulated when no plan can be made
    ("cli.py", "        buy_size_usd=_asked_size(args),\n", "        buy_size_usd=None,\n",
     "--preps", "800", "LESS NOW (fewer flags): ", "LESS NOW: 0"),
    # a channel that failed is never tried again
    ("monitor/action/alert.py", "        if retry is None or retry.running:\n", "        if True:\n",
     "--outages", "400", "ALERT DELIVERY: 400 tapes", "LATER NOW 0, NEVER NOW 0"),
    # ... or, the fifth reviewer's copy: no retry any more once one EXECUTE has got through to anyone.
    # The first alert of every tape still arrives on time; it is the later ones that are lost.
    ("monitor/action/alert.py", "            self.gate.delivered(decision, results, retry)\n",
     "            self.gate.delivered(decision, results, retry)\n"
     "            if decision.action == ACTION_EXECUTE and any(r.ok for r in results):\n"
     "                self.gate.take_retry = lambda decision: None      # type: ignore[method-assign]\n",
     "--outages", "600", "ALERT DELIVERY: 600 tapes", "(NOT THROUGH BY THEN: 0)"),
    # the open-interest rule silent whenever another rule has something to say (the fifth reviewer's other copy)
    ("monitor/cex_runner.py", "    if oi_delta is not None and oi_delta <= -OI_DROP_FLAG_PCT:\n",
     "    if oi_delta is not None and oi_delta <= -OI_DROP_FLAG_PCT and not reasons:\n",
     "--tickers", "600", "SEQUENCES THAT SAY LESS NOW: ", "SEQUENCES THAT SAY LESS NOW: 0"),
    # a price impact past any float dropped as "no figure"
    ("scanner/runner.py", '    if sim.get("price_impact_pct") == math.inf:\n', "    if False:\n",
     "--e2e", "800", "LESS END TO END NOW (", "LESS END TO END NOW: 0"),
    # GeckoTerminal: a pool with an odd count dropped
    ("common/geckoterminal.py", "                counts[side] = int(h24_tx[side] or 0)\n",
     "                counts[side] = int(h24_tx[side])\n            except TypeError:\n                return None\n",
     "--e2e", "1500", "LESS END TO END NOW (", "LESS END TO END NOW: 0"),
    # scan ending before the scan on an option it cannot use
    ("cli.py", "    problems = _scan_option_problems(args)\n    slippage_usable",
     "    problems = _scan_option_problems(args)\n    if problems:\n        return 3\n    slippage_usable",
     "--e2e", "600", "-> no verdict printed): ", "LESS END TO END NOW: 0"),
    # figures that put the liquidity at zero or below read from the healthier figure next to them
    ("monitor/source.py", "    if as_before is not None and as_before <= 0:\n", "    if False:\n",
     "--polls", "600", "LATER OR NEVER NOW OTHERWISE: ", "LATER OR NEVER NOW OTHERWISE: 0"),
    # an open interest that is not a plain number left out
    ("monitor/cex_source.py", '        oi = raw_measure(t.get("openInterest"))\n', "        oi = None\n",
     "--tickers", "600", "SEQUENCES THAT SAY LESS NOW: ", "SEQUENCES THAT SAY LESS NOW: 0"),
    # cex-prep ending in one line, before its screen is shown, when no plan can be made
    ("cli.py", "        return _cex_prep_without_plan(args, side, flags, notes, metrics, not_checked, verdict, str(e))\n",
     '        print(f"cex-prep: {e}", file=sys.stderr)\n        return 3\n',
     "--cex-preps", "600", "-> no verdict printed): ", "LESS IN CEX PREP NOW: 0"),
])
def test_a_milder_version_is_caught(tmp_path: Path, capsys, file, line, milder_line, section, size, says, gone) -> None:
    """The check has to be able to fail. Each of these is a copy of this version with one
    line made milder, of the kind a review found; the comparison must say so."""
    import shutil

    copy = tmp_path / "milder"
    shutil.copytree(ROOT / "memecheck", copy / "memecheck", ignore=shutil.ignore_patterns("__pycache__"))
    changed = copy / "memecheck" / file
    text = changed.read_text(encoding="utf-8")
    assert text.count(line) == 1
    changed.write_text(text.replace(line, milder_line), encoding="utf-8")
    sizes = {**ONLY, section: size}
    argv = ["--old", str(ROOT), "--new", str(copy), "--show", "1"] + [part for pair in sizes.items() for part in pair]
    assert compare.main(argv) == 1
    out = capsys.readouterr().out
    assert says in out and gone not in out and "FAILURES." in out
