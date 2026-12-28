"""Replaying the saved events, one tape each, and why the joined tape was wrong.

`corpus/` holds four real price collapses as hourly tapes. Up to 0.7.2 they were
also joined into one file, and replaying that file gave "100% recall". These tests
rebuild the joined tape exactly as 0.7.2 built it and pin what was wrong with it,
then pin what the four tapes say when each is replayed on its own.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from memecheck import cli
from memecheck.common.backtest import (
    DEFAULT_TOLERANCE_SECONDS,
    _load_labels,
    _load_tape,
    format_corpus,
    replay,
    replay_corpus,
)
from memecheck.monitor.decision import DEFAULT_CONFIG, DecisionConfig

CORPUS = Path(__file__).resolve().parents[1] / "corpus"
EVENTS = ["0x12d44f8b4d", "0x76a411f14a", "0xc0023e813a", "Ak7hDCxDSocD"]


def read_rows(path: Path) -> list[list[str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.reader(f))[1:]


def joined_as_0_7_2():
    """The 'aggregated' tape and labels as write_aggregated built them: each event's
    timestamps restarted from zero and shifted by 10 days per event."""
    tape: list[tuple[int, float, int]] = []      # (timestamp, liquidity, which event)
    labels: list[int] = []
    for i, name in enumerate(EVENTS):
        rows = read_rows(CORPUS / name / "tape.csv")
        t0, shift = int(rows[0][0]), i * 10 * 86400
        tape += [(shift + int(ts) - t0, float(liq), i) for ts, liq, _price in rows]
        labels.append(shift + int(read_rows(CORPUS / name / "labels.csv")[0][0]) - t0)
    return tape, labels


def test_the_corpus_is_the_four_events() -> None:
    assert sorted(p.name for p in CORPUS.iterdir() if p.is_dir()) == EVENTS
    assert not (CORPUS / "aggregated.csv").exists()          # the joined tape is gone
    assert [len(read_rows(CORPUS / name / "tape.csv")) for name in EVENTS] == [571, 1000, 1000, 706]


# ----------------------------- what was wrong with the joined tape ----------


def test_the_joined_tape_went_back_in_time() -> None:
    tape, labels = joined_as_0_7_2()
    stamps = [ts for ts, _liq, _event in tape]
    assert len(tape) == 3277
    assert len(set(stamps)) == 1484                          # more than half the rows share a timestamp
    backwards = [i for i in range(1, len(stamps)) if stamps[i] < stamps[i - 1]]
    assert backwards == [571, 1571, 2571]                    # at each of the three joins
    # 10 days were left for each event, and each ran longer than that
    for name in EVENTS:
        rows = read_rows(CORPUS / name / "tape.csv")
        assert (int(rows[-1][0]) - int(rows[0][0])) / 86400 > 10
    spans = [(int(r[-1][0]) - int(r[0][0])) / 86400 for r in (read_rows(CORPUS / n / "tape.csv") for n in EVENTS)]
    assert [round(s, 1) for s in spans] == [23.8, 41.6, 41.8, 29.4]


def test_a_labelled_moment_fell_on_rows_of_other_events() -> None:
    tape, labels = joined_as_0_7_2()
    owners = [sorted({event for ts, _liq, event in tape if ts == label}) for label in labels]
    # each label's timestamp, and the events whose rows carry that timestamp
    assert owners == [[0, 1], [1, 2, 3], [2], [1, 2, 3]]
    assert sum(len(o) > 1 for o in owners) == 3


def test_most_of_the_joined_tape_was_under_half_of_its_first_row() -> None:
    # The critical floor compares every row with the first row of the tape, so on the
    # joined tape every event was measured against the first event's first hour.
    tape, _labels = joined_as_0_7_2()
    first = tape[0][1]
    under = sum(1 for _ts, liq, _event in tape if liq < DEFAULT_CONFIG.critical_liq_ratio * first)
    assert under == 2516
    assert round(100 * under / len(tape)) == 77


def test_a_tape_that_goes_back_in_time_is_refused(tmp_path: Path) -> None:
    tape, _labels = joined_as_0_7_2()
    path = tmp_path / "joined.csv"
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["timestamp", "liquidity_usd", "price_usd"])
        writer.writerows([ts, liq, 1.0] for ts, liq, _event in tape)
    with pytest.raises(ValueError, match="goes back in time at row 572"):
        _load_tape(path)
    assert cli._run_backtest(_args(tape=str(path))) == 3
    # equal timestamps are not going back (one of the real tapes has a repeated hour)
    ok = tmp_path / "ok.csv"
    ok.write_text("timestamp,liquidity_usd,price_usd\n0,10,1\n3600,9,1\n3600,9,1\n7200,8,1\n")
    assert [e.ts for e in _load_tape(ok)] == [0.0, 3600.0, 3600.0, 7200.0]


# ----------------------------- each event on its own tape -------------------


def test_each_event_replayed_alone() -> None:
    events = replay_corpus(CORPUS)
    assert [e.name for e in events] == EVENTS
    assert [(e.rows, e.alarm_rows, e.detected) for e in events] == [
        (571, 175, 0), (1000, 494, 0), (1000, 755, 0), (706, 699, 1),
    ]
    assert sum(e.detected for e in events) == 1 and sum(e.labels for e in events) == 4
    assert [round(100 * e.alarm_rows / e.rows) for e in events] == [31, 49, 76, 99]
    # the one event whose labelled hour had an alarm: the alarm was already on before it
    last = events[-1]
    assert (last.alarm_rows_before_label, last.rows_before_label) == (128, 132)
    assert [(e.alarm_rows_before_label, e.rows_before_label) for e in events[:3]] == [(39, 365), (329, 744), (747, 984)]


def test_the_alarm_rows_are_exactly_the_rows_under_half_of_the_first() -> None:
    """On hourly bars the windowed rules never evaluate, so the replay reduces to one
    comparison per row, which can be done by hand."""
    for name, event in zip(EVENTS, replay_corpus(CORPUS)):
        tape = _load_tape(CORPUS / name / "tape.csv")
        first = tape[0].liquidity_usd
        under = [ev.ts for ev in tape if ev.liquidity_usd < DEFAULT_CONFIG.critical_liq_ratio * first]
        report = replay(tape, labels=_load_labels(CORPUS / name / "labels.csv"))
        assert [a["ts"] for a in report.actions] == under
        assert event.alarm_rows == len(under)
        assert all(a["reason"].startswith("Liquidity at ") for a in report.actions)


def test_the_proxy_at_the_labelled_hour_against_the_first_row() -> None:
    ratios = []
    for name in EVENTS:
        tape = _load_tape(CORPUS / name / "tape.csv")
        (label_ts, _kind), = _load_labels(CORPUS / name / "labels.csv")
        (row,) = [ev for ev in tape if ev.ts == label_ts]
        ratios.append(row.liquidity_usd / tape[0].liquidity_usd)
    # above the first row in two events, under half of it in one: nothing like a floor signal
    assert [round(r, 2) for r in ratios] == [3.08, 0.76, 7.38, 0.01]
    assert sum(r < DEFAULT_CONFIG.critical_liq_ratio for r in ratios) == 1


@pytest.mark.parametrize("ratio", [0.3, 0.4, 0.5, 0.6, 0.7])
def test_the_count_is_one_of_four_across_the_grid_0_7_2_shipped(ratio: float) -> None:
    events = replay_corpus(CORPUS, config=DecisionConfig(critical_liq_ratio=ratio))
    assert [e.detected for e in events] == [0, 0, 0, 1]


def test_the_bars_are_hourly_so_only_the_floor_can_fire() -> None:
    for name in EVENTS:
        tape = _load_tape(CORPUS / name / "tape.csv")
        steps = {b.ts - a.ts for a, b in zip(tape, tape[1:])}
        assert steps <= {0.0, 3600.0, 7200.0} and 3600.0 in steps
    assert DEFAULT_TOLERANCE_SECONDS == 60.0


# ----------------------------- the command ----------------------------------


def _args(**over):
    import argparse
    base = dict(cmd="backtest", tape=None, corpus=None, labels=None, critical_ratio=None, as_json=False)
    base.update(over)
    return argparse.Namespace(**base)


def test_backtest_corpus_prints_the_table(capsys) -> None:
    assert cli._run_backtest(_args(corpus=str(CORPUS))) == 0
    out = capsys.readouterr().out
    assert out == format_corpus(replay_corpus(CORPUS), DEFAULT_TOLERANCE_SECONDS) + "\n"
    assert "4 event(s), each on its own tape" in out
    assert "Labelled events with an alarm at the label: 1 of 4" in out
    assert "Rows with the alarm on:                     2123 of 3277 (65%)" in out
    assert "For comparison, an alarm that is always on: 4 of 4" in out
    assert "Ak7hDCxDSocD        706        699 (99%)         alarm         128 of 132" in out


def test_backtest_corpus_json(capsys) -> None:
    assert cli._run_backtest(_args(corpus=str(CORPUS), as_json=True, critical_ratio=0.3)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["labelled"], payload["detected"]) == (4, 1)
    assert [e["name"] for e in payload["events"]] == EVENTS
    assert payload["events"][0]["alarm_rows"] < 175          # a lower floor is under on fewer rows


def test_backtest_needs_exactly_one_of_tape_and_corpus(tmp_path: Path, capsys) -> None:
    assert cli._run_backtest(_args()) == 3
    assert cli._run_backtest(_args(tape="x.csv", corpus=str(CORPUS))) == 3
    assert capsys.readouterr().err.count("give either a tape file or --corpus DIR") == 2
    assert cli._run_backtest(_args(corpus=str(tmp_path / "missing"))) == 3
    assert "no corpus folder" in capsys.readouterr().err
    (tmp_path / "empty-event").mkdir()
    assert cli._run_backtest(_args(corpus=str(tmp_path))) == 3
    assert "no <event>/tape.csv + labels.csv pairs" in capsys.readouterr().err


def test_a_single_tape_still_replays(capsys) -> None:
    name = EVENTS[3]
    code = cli._run_backtest(_args(tape=str(CORPUS / name / "tape.csv"),
                                   labels=str(CORPUS / name / "labels.csv"), as_json=True))
    payload = json.loads(capsys.readouterr().out)
    assert code == 0 and payload["ticks"] == 706
    assert payload["decisions"]["ALERT"] + payload["decisions"]["EXECUTE"] == 699
    assert payload["labels_summary"]["rugs_detected"] == 1


# ----------------------------- what the review of 0.8.0 found ---------------


def test_the_count_depends_on_how_far_from_the_label_an_alarm_may_be() -> None:
    """1 of 4 is the count when the alarm has to be on the labelled row itself (the
    default, 60 seconds either side, on hourly rows). Allowed to be further away it
    rises, as it must when the alarm is on for a third to nearly all of the rows."""
    counts = {hours: sum(e.detected for e in replay_corpus(CORPUS, tolerance_seconds=hours * 3600))
              for hours in (1, 2, 4, 8, 24)}
    assert counts == {1: 2, 2: 3, 4: 3, 8: 4, 24: 4}
    assert sum(e.detected for e in replay_corpus(CORPUS)) == 1


def test_the_column_of_the_saved_tapes_is_dollar_volume_times_price() -> None:
    """0.7.2 took GeckoTerminal's volume, which is in dollars, for a token count and
    multiplied it by the close. Dividing by the price gives the hour's dollar volume back,
    except on the rows that sit on the one-cent floor."""
    first_volumes, at_label, on_floor = [], [], []
    for name in EVENTS:
        tape = _load_tape(CORPUS / name / "tape.csv")
        (label_ts, _kind), = _load_labels(CORPUS / name / "labels.csv")
        (row,) = [ev for ev in tape if ev.ts == label_ts]
        volume = lambda ev: ev.liquidity_usd / ev.price_usd       # noqa: E731
        first_volumes.append(round(volume(tape[0])))
        at_label.append(volume(row) / volume(tape[0]))
        on_floor.append(sum(1 for ev in tape if ev.liquidity_usd <= 0.01))
    assert first_volumes == [191088, 84858, 23281, 683479]         # plausible hourly dollar volumes
    assert [round(r, 2) for r in at_label[:3]] == [0.70, 3.21, 36.05] and round(at_label[3], 3) == 0.009
    assert on_floor == [0, 0, 213, 10]                             # there the volume cannot be recovered


def test_a_tape_built_now_holds_dollar_volume(tmp_path: Path) -> None:
    from memecheck.common.corpus import RugCandidate, write_tape

    rows = [[1000, 1.0, 1.0, 1.0, 0.002, 150_000.0], [4600, 1.0, 1.0, 1.0, 0.001, 0.0]]
    candidate = RugCandidate(chain="solana", pool_address="P", pool_name="T / SOL", peak_ts=1000,
                             peak_close=0.002, rug_ts=4600, rug_close=0.001, ohlcv_rows=rows)
    tape_path, _labels = write_tape(candidate, tmp_path / "event")
    tape = _load_tape(tape_path)
    assert [ev.liquidity_usd for ev in tape] == [150_000.0, 0.01]     # the volume itself; an idle hour is the floor
    assert [ev.price_usd for ev in tape] == [0.002, 0.001]


def _event_folder(root: Path, name: str, rows: list[tuple[int, float]], label: int = None) -> None:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "tape.csv").write_text(
        "timestamp,liquidity_usd,price_usd\n" + "".join(f"{ts},{liq},1\n" for ts, liq in rows))
    if label is not None:
        (folder / "labels.csv").write_text(f"timestamp,event\n{label},rug\n")


def test_a_folder_that_is_not_a_whole_event_is_passed_over(tmp_path: Path) -> None:
    _event_folder(tmp_path, "a-tape-without-labels", [(0, 100.0), (3600, 10.0)])
    (tmp_path / "b-empty").mkdir()
    (tmp_path / "c-labels-are-a-folder").mkdir()
    (tmp_path / "c-labels-are-a-folder" / "labels.csv").mkdir()
    _event_folder(tmp_path, "d-complete", [(0, 100.0), (3600, 100.0), (7200, 10.0)], label=7200)
    events = replay_corpus(tmp_path)
    assert [e.name for e in events] == ["d-complete"]
    assert (events[0].rows, events[0].alarm_rows, events[0].detected, events[0].rows_before_label) == (3, 1, 1, 2)


def test_alert_rows_count_as_alarm_rows_too(tmp_path: Path) -> None:
    # 5-second readings each 0.9% under the one before: after five minutes the 60 s change is
    # 0.991**12 - 1 = -10.3% and the 300 s change far beyond -15%, so the slow-bleed rule
    # alerts, then escalates; the pool is still above half of its start until reading 77
    assert 0.991 ** 12 - 1 < -0.10 and 0.991 ** 76 > 0.5
    rows = [(5 * i, 1000.0 * (0.991 ** i)) for i in range(80)]
    _event_folder(tmp_path, "bleed", rows, label=5 * 79)
    (event,) = replay_corpus(tmp_path)
    report = replay(_load_tape(tmp_path / "bleed" / "tape.csv"))
    assert report.alert_count > 0 and report.execute_count > 0
    assert event.alarm_rows == report.alert_count + report.execute_count
    # "before the label" stops one tolerance (60 s) short of it
    before = [a for a in report.actions if a["ts"] < 5 * 79 - DEFAULT_TOLERANCE_SECONDS]
    assert event.alarm_rows_before_label == len(before) > 0 and event.detected == 1
    assert event.rows_before_label == sum(1 for ts, _liq in rows if ts < 5 * 79 - DEFAULT_TOLERANCE_SECONDS)


@pytest.mark.parametrize("row", ["3600,nan,1", "3600,inf,1", "3600,-5,1", "nan,90,1", "3600,90,nan", "3600,90,-inf"])
def test_a_tape_row_that_is_not_a_number_is_refused(tmp_path: Path, capsys, row: str) -> None:
    """ "nan" parses as a float, and every comparison with it is false: up to 0.7.2 such
    a row went through the rules as if nothing had happened."""
    path = tmp_path / "odd.csv"
    path.write_text(f"timestamp,liquidity_usd,price_usd\n0,100,1\n{row}\n7200,40,1\n")
    with pytest.raises(ValueError, match="bad tape row 2: timestamp, liquidity_usd and price_usd have to be"):
        _load_tape(path)
    assert cli._run_backtest(_args(tape=str(path))) == 3
    assert "bad tape row 2" in capsys.readouterr().err


def test_a_reading_of_zero_is_a_tape_row_like_any_other(tmp_path: Path) -> None:
    path = tmp_path / "drained.csv"
    path.write_text("timestamp,liquidity_usd,price_usd\n0,100,1\n3600,0,0\n")
    assert [ev.liquidity_usd for ev in _load_tape(path)] == [100.0, 0.0]


def test_a_corpus_holding_a_refused_tape_exits_3(tmp_path: Path, capsys) -> None:
    _event_folder(tmp_path, "backwards", [(0, 100.0), (3600, 90.0), (1800, 80.0)], label=3600)
    assert cli._run_backtest(_args(corpus=str(tmp_path))) == 3
    assert "goes back in time at row 3" in capsys.readouterr().err


def test_backtest_options_it_cannot_use(tmp_path: Path, capsys) -> None:
    tape = str(CORPUS / EVENTS[0] / "tape.csv")
    assert cli._run_backtest(_args(tape=str(CORPUS))) == 3                          # a folder is not a tape
    assert "no tape file at" in capsys.readouterr().err
    assert cli._run_backtest(_args(tape=tape, labels=str(CORPUS))) == 3
    assert "no labels file at" in capsys.readouterr().err
    assert cli._run_backtest(_args(corpus=str(CORPUS), labels=tape)) == 3
    assert "--labels goes with a single tape" in capsys.readouterr().err
    for ratio in (float("nan"), 0.0, -0.5, 1.5, float("inf")):
        assert cli._run_backtest(_args(tape=tape, critical_ratio=ratio)) == 3
        assert "--critical-ratio has to be above 0 and at most 1" in capsys.readouterr().err
    assert cli._run_backtest(_args(tape=tape, critical_ratio=1.0)) == 0

