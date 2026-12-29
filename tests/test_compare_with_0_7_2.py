"""The correction is held to one rule: never milder than 0.7.2.

`scripts/compare_with_0_7_2.py` runs both versions on the same generated inputs.
Here it is run against the code of the v0.7.2 tag, taken from this repository's
own history, at a size that keeps the suite quick. Where there is no git history
(an sdist, a shallow CI checkout) that test is skipped; the CI job `compare`
runs the script at full size.
"""

from __future__ import annotations

import importlib.util
import io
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
    """The comparison at its default size (20,000 answers, 2,000 tapes), run once."""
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
    assert out.count("LATER NOW 0, NEVER NOW 0") == 2 and "MILDER NOW" not in out and "FEWER FLAGS" not in out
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
    assert compare.main(["--old", str(ROOT), "--new", str(ROOT), "--cases", "400", "--tapes", "40"]) == 0
    out = capsys.readouterr().out
    assert "flagged or refused less than under 0.7.2: 0" in out
    assert "earlier now 0, now only 0" in out and "LATER NOW 0, NEVER NOW 0" in out


def test_the_generated_inputs_are_the_same_every_time() -> None:
    for i in (0, 7, 311):
        assert repr(compare.scan_case("s", i)) == repr(compare.scan_case("s", i))
        assert compare.tape("s", i) == compare.tape("s", i)
    assert repr(compare.scan_case("s", 1)) != repr(compare.scan_case("t", 1))
    kinds = {compare.tape("s", i)[0] for i in range(200)}
    assert kinds == {"calm", "step", "steps", "bleed", "bump_then_fall", "v", "noisy_bleed", "staircase", "pull"}
    spoiled = sum(bool(compare.scan_case("s", i)["changed"]) for i in range(400))
    assert 250 < spoiled < 350                  # about three in four answers carry something that does not belong


def test_a_milder_version_is_caught(tmp_path: Path, capsys) -> None:
    """The check has to be able to fail. A copy of this version in which the honeypot
    verdict is read from the JSON boolean `true` only is milder than 0.7.2, and the
    comparison must say so."""
    import shutil

    copy = tmp_path / "milder"
    shutil.copytree(ROOT / "memecheck", copy / "memecheck", ignore=shutil.ignore_patterns("__pycache__"))
    analyzers = copy / "memecheck" / "common" / "analyzers.py"
    text = analyzers.read_text(encoding="utf-8")
    assert text.count("    trapped = bool(is_honeypot)\n") == 1
    analyzers.write_text(text.replace("    trapped = bool(is_honeypot)\n", "    trapped = is_honeypot is True\n"),
                         encoding="utf-8")
    assert compare.main(["--old", str(ROOT), "--new", str(copy), "--cases", "3000", "--tapes", "0", "--show", "1"]) == 1
    out = capsys.readouterr().out
    assert "MILDER NOW: HONEYPOT -> " in out and "FAILURES." in out


def test_the_comparison_refuses_a_folder_without_the_package(tmp_path: Path, capsys) -> None:
    with pytest.raises(SystemExit) as stop:
        compare.main(["--old", str(tmp_path)])
    assert stop.value.code == 2 and "no memecheck package in" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        compare.main([])
    assert "--old is required" in capsys.readouterr().err


def test_fewer_flags_are_caught_even_when_the_verdict_is_honeypot(capsys) -> None:
    old = {"i": 0, "verdict": "HONEYPOT", "flags": 2, "code": 2}
    assert compare.compare_scans([old], [dict(old, flags=1)], "s", 0) == 1
    assert "FEWER FLAGS NOW" in capsys.readouterr().out


def test_the_comparison_rejects_unpaired_cases_and_ticks() -> None:
    scan = {"i": 0, "verdict": "RISKY", "flags": 1, "code": 1}
    tape = {"i": 0, "said": [0, 2, 2]}
    with pytest.raises(ValueError, match="scan"):
        compare.compare_scans([scan], [], "s", 0)
    with pytest.raises(ValueError, match="scan"):
        compare.compare_scans([scan], [dict(scan, i=1)], "s", 0)
    with pytest.raises(ValueError, match="tape"):
        compare.compare_tapes([tape], [])
    with pytest.raises(ValueError, match="tick"):
        compare.compare_tapes([tape], [dict(tape, said=[0, 2])])


def test_the_worker_must_return_every_requested_case(monkeypatch) -> None:
    def short_run(*args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout='{"i":0}\n')

    monkeypatch.setattr(compare.subprocess, "run", short_run)
    with pytest.raises(ValueError, match="expected 2"):
        compare._run_version(ROOT, "scans", "s", 2)
