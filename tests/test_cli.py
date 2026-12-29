"""Command-line dispatch: every subcommand reaches its own function with the
arguments as typed, and the process exits with what that function returned.

The functions themselves are replaced here; what they do is tested where they live.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from memecheck import cli
from memecheck.monitor import cex_runner, hl_stream
from memecheck.monitor import runner as watch_runner

ADDR = "0x1111111111111111111111111111111111111111"
SAMPLES = Path(__file__).resolve().parents[1] / "samples"


def run(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    return int(stop.value.code or 0)


def capture(monkeypatch, name: str, returns: int) -> list[argparse.Namespace]:
    seen: list[argparse.Namespace] = []

    def fake(args: argparse.Namespace) -> int:
        seen.append(args)
        return returns

    monkeypatch.setattr(cli, name, fake)
    return seen


@pytest.mark.parametrize("argv, function, exit_code", [
    (["scan", ADDR], "_run_scan", 3),
    (["watch", ADDR], "_run_watch", 0),
    (["calc", "--liq", "1", "--lev", "5"], "_run_calc", 0),
    (["plan", "--account", "1000", "--entry", "1", "--stop", "0.9"], "_run_plan", 1),
    (["prep", ADDR, "--account", "1000", "--entry", "1", "--stop", "0.9"], "_run_prep", 2),
    (["cex-check", "XRP"], "_run_cex_check", 1),
    (["cex-prep", "XRP", "--account", "1000", "--entry", "1", "--stop", "0.9"], "_run_cex_prep", 2),
    (["cex-watch", "XRP"], "_run_cex_watch", 0),
    (["journal"], "_run_journal", 0),
    (["backtest", "tape.csv"], "_run_backtest", 3),
    (["sweep", "tape.csv", "labels.csv"], "_run_sweep", 0),
])
def test_each_command_reaches_its_function_and_its_exit_code_is_the_process_exit(
    monkeypatch, argv, function, exit_code
) -> None:
    seen = capture(monkeypatch, function, exit_code)
    assert run(argv) == exit_code
    assert len(seen) == 1 and seen[0].cmd == argv[0]


def test_a_bare_address_is_a_scan_and_bare_liq_lev_is_a_calc(monkeypatch) -> None:
    scans = capture(monkeypatch, "_run_scan", 1)
    calcs = capture(monkeypatch, "_run_calc", 0)
    assert run([ADDR, "--chain", "base", "--buy-size", "50"]) == 1
    assert (scans[0].address, scans[0].chain, scans[0].buy_size) == (ADDR, "base", 50.0)
    assert run(["--liq", "0.01", "--lev", "5"]) == 0
    assert (calcs[0].liq, calcs[0].lev) == (0.01, 5.0)


def test_no_arguments_shows_the_menu(capsys) -> None:
    assert run([]) == 0
    menu = capsys.readouterr().out
    for command in ("scan <ADDRESS>", "watch <ADDRESS>", "prep <ADDRESS>", "cex-check <SYMBOL>", "journal", "backtest"):
        assert command in menu
    assert "does not sign or send transactions" in menu


def test_the_scan_defaults(monkeypatch) -> None:
    scans = capture(monkeypatch, "_run_scan", 0)
    run(["scan", ADDR])
    a = scans[0]
    assert (a.chain, a.as_json, a.buy_size, a.max_slippage, a.fee_bps, a.check_deployer) == (
        None, False, None, 5.0, None, False)


def test_scan_passes_what_was_typed_to_the_scanner_and_returns_its_code(monkeypatch) -> None:
    calls = []

    def fake_run_token(addr, **kwargs):
        calls.append((addr, kwargs))
        return {"verdict": "x", "flags": [], "sources": {}}, 3

    monkeypatch.setattr(cli, "run_token", fake_run_token)
    assert run(["scan", f"  {ADDR} ", "--chain", "arb", "--buy-size", "120", "--max-slippage", "3", "--fee-bps", "25"]) == 3
    assert calls == [(ADDR, {"forced_chain": "arb", "as_json": False, "buy_size_usd": 120.0,
                            "max_slippage_pct": 3.0, "fee_bps_override": 25})]


def test_watch_hands_its_options_to_the_monitor(monkeypatch, tmp_path: Path) -> None:
    calls = []
    monkeypatch.setattr(watch_runner, "run_watch_cli", lambda **kwargs: calls.append(kwargs) or 0)
    assert run(["watch", ADDR]) == 0
    assert calls[0] == {"address": ADDR, "forced_chain": None, "interval": 5.0, "max_ticks": None,
                        "audit_enabled": True, "audit_dir": None, "latency_log": None,
                        "alert_repeat_seconds": 300.0}
    assert run(["watch", ADDR, "--chain", "base", "--interval", "7", "--max-ticks", "3", "--no-audit",
                "--audit-dir", str(tmp_path), "--alert-repeat", "0"]) == 0
    assert calls[1] == {"address": ADDR, "forced_chain": "base", "interval": 7.0, "max_ticks": 3,
                        "audit_enabled": False, "audit_dir": tmp_path, "latency_log": None,
                        "alert_repeat_seconds": 0.0}


def test_cex_watch_hands_its_options_to_the_monitor(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(cex_runner, "run_cex_watch_cli", lambda **kwargs: calls.append(kwargs) or 3)
    assert run(["cex-watch", "XRP", "--side", "short", "--alert-repeat", "60"]) == 3
    assert calls == [{"symbol": "XRP", "side": "short", "interval": 30.0, "max_ticks": None,
                      "audit_enabled": True, "audit_dir": None, "alert_repeat_seconds": 60.0}]


def test_hl_stream_is_dispatched(monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(hl_stream, "run_hl_stream_cli", lambda args: seen.append(args) or 0)
    assert run(["hl-stream", "BTC", "--max-events", "2"]) == 0
    assert (seen[0].coin, seen[0].mids, seen[0].max_events) == ("BTC", False, 2)


def test_an_unknown_option_is_an_argparse_error() -> None:
    assert run(["scan", ADDR, "--no-such-option"]) == 2


def test_the_journal_starts_empty(capsys) -> None:
    assert run(["journal"]) == 0
    assert "no journal entries yet" in capsys.readouterr().out


def test_the_shipped_sample_tapes_replay(capsys) -> None:
    assert run(["backtest", str(SAMPLES / "clean.csv")]) == 0
    assert "NONE=" in capsys.readouterr().out
    assert run(["backtest", str(SAMPLES / "atomic_pull.csv"), "--labels", str(SAMPLES / "atomic_pull.labels.csv")]) == 0
    out = capsys.readouterr().out
    assert "Rugs in labels:   1" in out and "Rugs detected:    1" in out


def test_sweep_on_a_sample_and_on_files_it_cannot_use(tmp_path: Path, capsys) -> None:
    tape, labels = str(SAMPLES / "atomic_pull.csv"), str(SAMPLES / "atomic_pull.labels.csv")
    assert run(["sweep", tape, labels, "--critical-ratios", "0.4,0.5", "--large-event-pcts", "-20",
                "--slow-bleed-60s-pcts", "-10"]) == 0
    assert capsys.readouterr().out.count("│ ") > 10
    assert run(["sweep", str(tmp_path / "missing.csv"), labels]) == 3
    err = capsys.readouterr().err
    assert err.startswith("sweep: ") and "Traceback" not in err
    assert run(["sweep", tape, labels, "--critical-ratios", "0.4,oops"]) == 3
    assert "bad grid value 'oops'" in capsys.readouterr().err
    assert run(["sweep", tape, labels, "--critical-ratios", ","]) == 3
    assert "all three grids must be non-empty" in capsys.readouterr().err


def test_looking_at_the_journal_creates_nothing(tmp_path: Path, capsys) -> None:
    from memecheck.common import journal

    assert not journal._DEFAULT_PATH.exists()
    assert run(["journal", "--json"]) == 0
    assert capsys.readouterr().out.strip() == "[]"
    assert not journal._DEFAULT_PATH.exists() and not journal._DEFAULT_PATH.parent.exists()
    elsewhere = tmp_path / "no-such-folder" / "j.sqlite"
    assert run(["journal", "--path", str(elsewhere)]) == 0
    assert "no journal entries yet" in capsys.readouterr().out and not elsewhere.parent.exists()
    journal.log_entry(venue="cex", symbol_or_addr="XRP", side="long", account_usd=1.0, entry_price=1.0,
                      stop_price=0.5, leverage=1.0, position_notional_usd=1.0, risk_usd=0.5,
                      verdict="clean", refused=False, forced=False, path=elsewhere)
    assert run(["journal", "--path", str(elsewhere)]) == 0
    assert "XRP" in capsys.readouterr().out


def test_sweep_options_it_cannot_use(capsys) -> None:
    tape, labels = str(SAMPLES / "atomic_pull.csv"), str(SAMPLES / "atomic_pull.labels.csv")
    assert run(["sweep", tape, labels, "--tolerance", "nan"]) == 3
    assert "--tolerance has to be zero or more seconds" in capsys.readouterr().err
    assert run(["sweep", tape, labels, "--tolerance", "-1"]) == 3
    capsys.readouterr()
    assert run(["sweep", tape, labels, "--tolerance", "0", "--critical-ratios", "0.5",
                "--large-event-pcts", "-20", "--slow-bleed-60s-pcts", "-10"]) == 0
    capsys.readouterr()
    assert run(["sweep", tape, labels, "--critical-ratios", "0.5,nan"]) == 3
    assert "grid values have to be finite numbers" in capsys.readouterr().err



def test_sweep_prints_undefined_f1_when_every_alarm_misses_the_label(tmp_path: Path, capsys) -> None:
    import json

    tape, labels = tmp_path / "pool.csv", tmp_path / "labels.csv"
    tape.write_text("timestamp,liquidity_usd,price_usd\n0,100000,1\n3600,10000,1\n")
    labels.write_text("timestamp,event\n0,rug\n")
    args = ["sweep", str(tape), str(labels), "--critical-ratios", "0.5",
            "--large-event-pcts", "-20", "--slow-bleed-60s-pcts", "-10"]
    assert run(args + ["--json"]) == 0
    point, = json.loads(capsys.readouterr().out)["pareto_frontier"]
    assert (point["precision"], point["recall"], point["f1"]) == (0.0, 0.0, None)
    assert run(args) == 0
    assert "P=0.00%  R=0.00%  F1=N/A" in capsys.readouterr().out
