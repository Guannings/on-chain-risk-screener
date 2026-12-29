"""Backtest harness — replay a tape against the Decider.

Tape format (CSV, header row required):
    timestamp,liquidity_usd,price_usd

Optional labels file (CSV, header row):
    timestamp,event
where `event` is one of `rug`, `migration`, `none`.

The harness feeds events from the tape into MonitorState + Decider tick by
tick, records every non-NONE decision, and optionally computes precision
and recall vs labels.

A "rug" is considered detected if any `ALERT` or `EXECUTE` decision fires
within `--tolerance` seconds of a labelled `rug` event. Precision is
detections / total non-NONE decisions; recall is detections / total rugs.

One tape is one pool, in time order
-----------------------------------
The decision engine measures everything against the first row (L0) and over
rolling time windows, so a tape has to be a single pool's readings in the
order they were taken. Several pools are replayed one tape at a time
(`replay_corpus`, `memecheck backtest --corpus DIR`), each with its own L0.

Up to 0.7.2 the corpus builder joined its tapes into one file, 10 days apart,
although they ran 24 to 42 days each. The joined tape went back in time three
times, measured every pool against the first pool's first row, and matched a
labelled moment to whichever pool's rows shared its timestamp. Replaying that
file is what produced the "100% recall" this project used to state. `_load_tape`
now refuses a tape that goes back in time.

What a replay can and cannot show
---------------------------------
Recall alone says little: an alarm that is always on has 100% of it. Read it
next to the share of rows on which the alarm was on at all. And the windowed
rules (10 s, 60 s, 300 s) only evaluate on tapes sampled about as often as the
live monitor polls; on hourly bars nothing but the critical floor can fire.
"""

from __future__ import annotations

import csv
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from memecheck.monitor.decision import (
    ACTION_ALERT,
    ACTION_EXECUTE,
    ACTION_NONE,
    DEFAULT_CONFIG,
    Decider,
    DecisionConfig,
)
from memecheck.monitor.source import LiquidityEvent
from memecheck.monitor.state import MonitorState


DEFAULT_TOLERANCE_SECONDS: float = 60.0


@dataclass(frozen=True)
class BacktestReport:
    ticks: int
    none_count: int
    alert_count: int
    execute_count: int
    actions: list[dict[str, Any]] = field(default_factory=list)
    rugs_in_labels: int = 0
    rugs_detected: int = 0
    false_positives: int = 0
    precision: Optional[float] = None
    recall: Optional[float] = None
    f1: Optional[float] = None
    # Per-tick confusion matrix (binary classification per observation):
    # ground truth = "this tick is within tolerance of a labelled rug",
    # prediction   = "this tick fired ALERT or EXECUTE".
    # This is the right framing for ROC sweeps; the event-level numbers
    # above are kept for human-readable reporting.
    tp_ticks: int = 0
    fp_ticks: int = 0
    fn_ticks: int = 0
    tn_ticks: int = 0
    fpr_ticks: Optional[float] = None    # FP / (FP + TN)
    # Tick-level precision/recall/specificity. The event-level numbers above
    # answer "what fraction of rugs did we catch"; these answer "of the ticks
    # we flagged, how many were inside the labelled rug window".
    tick_precision: Optional[float] = None   # TP / (TP + FP)
    tick_recall: Optional[float] = None      # TP / (TP + FN)   (same as sensitivity)
    tick_specificity: Optional[float] = None # TN / (TN + FP)
    tolerance_seconds: float = DEFAULT_TOLERANCE_SECONDS


def _dumps(payload: Any, **kwargs: Any) -> str:
    """json.dumps with floats that are not finite as null, so that what is printed is JSON."""
    from memecheck.common.format import json_safe

    return json.dumps(json_safe(payload), allow_nan=False, **kwargs)


def _load_tape(path: Path) -> list[LiquidityEvent]:
    events: list[LiquidityEvent] = []
    with path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for number, row in enumerate(reader, start=1):
            try:
                ts = float(row["timestamp"])
                liq = float(row["liquidity_usd"])
                price = float(row["price_usd"])
            except (KeyError, ValueError, TypeError) as e:
                raise ValueError(f"bad tape row {row!r}: {e}")
            # "nan" and "inf" parse as floats. Every comparison with nan is false, so
            # such a row would pass through the rules as if nothing had happened.
            if not (math.isfinite(ts) and math.isfinite(liq) and math.isfinite(price)) or liq < 0:
                raise ValueError(
                    f"bad tape row {number}: timestamp, liquidity_usd and price_usd have to be "
                    f"finite numbers, and liquidity_usd not negative ({row!r})"
                )
            if events and ts < events[-1].ts:
                raise ValueError(
                    f"tape goes back in time at row {number} "
                    f"({ts:g} after {events[-1].ts:g}). A tape is one pool's readings in "
                    "time order; replay several pools one tape each (--corpus)."
                )
            events.append(
                LiquidityEvent(
                    ts=ts,
                    base_reserve=0.0,
                    quote_reserve=0.0,
                    quote_price_usd=1.0,
                    liquidity_usd=liq,
                    price_usd=price,
                    source="tape",
                )
            )
    return events


def _load_labels(path: Path) -> list[tuple[float, str]]:
    labels: list[tuple[float, str]] = []
    with path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ts = float(row["timestamp"])
            evt = (row.get("event") or "none").strip().lower()
            labels.append((ts, evt))
    return labels


def replay(
    tape: list[LiquidityEvent],
    *,
    config: DecisionConfig = DEFAULT_CONFIG,
    labels: Optional[list[tuple[float, str]]] = None,
    tolerance_seconds: float = DEFAULT_TOLERANCE_SECONDS,
) -> BacktestReport:
    state = MonitorState()
    decider = Decider(config)

    actions: list[dict[str, Any]] = []
    none_count = 0
    alert_count = 0
    execute_count = 0

    for ev in tape:
        state.add(ev)
        dec = decider.decide(state)
        if dec.action == ACTION_NONE:
            none_count += 1
            continue
        actions.append({
            "ts": ev.ts,
            "action": dec.action,
            "reason": dec.reason,
            "liquidity_usd": ev.liquidity_usd,
            "delta_vs_baseline_pct": dec.metrics.get("delta_vs_baseline_pct"),
        })
        if dec.action == ACTION_ALERT:
            alert_count += 1
        elif dec.action == ACTION_EXECUTE:
            execute_count += 1

    rugs_in_labels = 0
    rugs_detected = 0
    false_positives = 0
    precision: Optional[float] = None
    recall: Optional[float] = None
    f1: Optional[float] = None
    tp_ticks = fp_ticks = fn_ticks = tn_ticks = 0
    fpr_ticks: Optional[float] = None

    if labels is not None:
        rug_times = [ts for ts, evt in labels if evt == "rug"]
        rugs_in_labels = len(rug_times)

        # Event-level (existing): a non-NONE action within tolerance of a
        # labelled rug counts as a detection. Each rug detected at most once.
        unmatched_actions = list(actions)
        for rug_ts in rug_times:
            matched_idx: Optional[int] = None
            for i, a in enumerate(unmatched_actions):
                if abs(a["ts"] - rug_ts) <= tolerance_seconds:
                    matched_idx = i
                    break
            if matched_idx is not None:
                rugs_detected += 1
                unmatched_actions.pop(matched_idx)

        false_positives = len(unmatched_actions)
        total_actions = alert_count + execute_count
        if total_actions > 0:
            precision = (total_actions - false_positives) / total_actions
        if rugs_in_labels > 0:
            recall = rugs_detected / rugs_in_labels
        if precision is not None and recall is not None and (precision + recall) > 0:
            f1 = 2 * precision * recall / (precision + recall)

        # Per-tick confusion matrix. For each tape tick:
        #   y_true = any labelled rug within ±tolerance of this tick's ts
        #   y_pred = this tick fired ALERT or EXECUTE
        action_ts_set = {a["ts"] for a in actions}
        for ev in tape:
            near_rug = any(abs(ev.ts - rt) <= tolerance_seconds for rt in rug_times)
            fired = ev.ts in action_ts_set
            if near_rug and fired:
                tp_ticks += 1
            elif near_rug and not fired:
                fn_ticks += 1
            elif not near_rug and fired:
                fp_ticks += 1
            else:
                tn_ticks += 1
        denom = fp_ticks + tn_ticks
        if denom > 0:
            fpr_ticks = fp_ticks / denom
        tick_precision: Optional[float] = None
        tick_recall: Optional[float] = None
        tick_specificity: Optional[float] = None
        if (tp_ticks + fp_ticks) > 0:
            tick_precision = tp_ticks / (tp_ticks + fp_ticks)
        if (tp_ticks + fn_ticks) > 0:
            tick_recall = tp_ticks / (tp_ticks + fn_ticks)
        if (tn_ticks + fp_ticks) > 0:
            tick_specificity = tn_ticks / (tn_ticks + fp_ticks)
    else:
        tick_precision = None
        tick_recall = None
        tick_specificity = None

    return BacktestReport(
        ticks=len(tape),
        none_count=none_count,
        alert_count=alert_count,
        execute_count=execute_count,
        actions=actions,
        rugs_in_labels=rugs_in_labels,
        rugs_detected=rugs_detected,
        false_positives=false_positives,
        precision=precision,
        recall=recall,
        f1=f1,
        tp_ticks=tp_ticks,
        fp_ticks=fp_ticks,
        fn_ticks=fn_ticks,
        tn_ticks=tn_ticks,
        fpr_ticks=fpr_ticks,
        tick_precision=tick_precision,
        tick_recall=tick_recall,
        tick_specificity=tick_specificity,
        tolerance_seconds=tolerance_seconds,
    )


@dataclass(frozen=True)
class CorpusEvent:
    """One labelled event of a corpus, replayed on its own tape."""
    name: str
    rows: int
    alarm_rows: int                 # rows whose decision was ALERT or EXECUTE
    labels: int                     # labelled events on the tape (the builder writes one)
    detected: int                   # of those, how many had an alarm within the tolerance
    rows_before_label: int          # rows earlier than the first label (less the tolerance)
    alarm_rows_before_label: int    # of those, how many already had the alarm on


def replay_corpus(
    root: Path,
    *,
    config: DecisionConfig = DEFAULT_CONFIG,
    tolerance_seconds: float = DEFAULT_TOLERANCE_SECONDS,
) -> list[CorpusEvent]:
    """Replay every `<root>/<event>/tape.csv` against its own `labels.csv`.

    Each tape gets a fresh state and a fresh decision engine, so each pool is
    measured against its own first row. Folders without both files are skipped.
    """
    out: list[CorpusEvent] = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        tape_path, labels_path = folder / "tape.csv", folder / "labels.csv"
        if not tape_path.is_file() or not labels_path.is_file():
            continue
        tape = _load_tape(tape_path)
        labels = _load_labels(labels_path)
        report = replay(tape, config=config, labels=labels, tolerance_seconds=tolerance_seconds)
        rug_times = [ts for ts, evt in labels if evt == "rug"]
        cutoff = (min(rug_times) - tolerance_seconds) if rug_times else float("inf")
        out.append(CorpusEvent(
            name=folder.name,
            rows=report.ticks,
            alarm_rows=report.alert_count + report.execute_count,
            labels=report.rugs_in_labels,
            detected=report.rugs_detected,
            rows_before_label=sum(1 for ev in tape if ev.ts < cutoff),
            alarm_rows_before_label=sum(1 for a in report.actions if a["ts"] < cutoff),
        ))
    return out


def format_corpus(events: list[CorpusEvent], tolerance_seconds: float) -> str:
    lines = [
        f"=== CORPUS REPLAY — {len(events)} event(s), each on its own tape ===",
        f"  Tolerance: ±{tolerance_seconds:.0f}s around the labelled row",
        "",
        f"  {'event':<16s} {'rows':>6s} {'alarm on':>16s} {'at the label':>13s} {'on before it':>18s}",
    ]
    for e in events:
        share = f"{e.alarm_rows} ({e.alarm_rows / e.rows:.0%})" if e.rows else "0"
        before = (
            f"{e.alarm_rows_before_label} of {e.rows_before_label}"
            if e.rows_before_label else "-"
        )
        at_label = "-" if not e.labels else ("alarm" if e.detected == e.labels else "no alarm")
        lines.append(f"  {e.name:<16s} {e.rows:>6d} {share:>16s} {at_label:>13s} {before:>18s}")
    labelled = sum(e.labels for e in events)
    detected = sum(e.detected for e in events)
    rows = sum(e.rows for e in events)
    alarms = sum(e.alarm_rows for e in events)
    lines.append("")
    lines.append(f"  Labelled events with an alarm at the label: {detected} of {labelled}")
    if rows:
        lines.append(f"  Rows with the alarm on:                     {alarms} of {rows} ({alarms / rows:.0%})")
    lines.append(f"  For comparison, an alarm that is always on: {labelled} of {labelled}")
    return "\n".join(lines)


def run_corpus_cli(
    corpus_dir: str,
    *,
    critical_ratio_override: Optional[float] = None,
    as_json: bool = False,
) -> int:
    root = Path(corpus_dir)
    if not root.is_dir():
        print(f"backtest: no corpus folder at {root}", file=sys.stderr)
        return 3
    config = DEFAULT_CONFIG
    if critical_ratio_override is not None:
        config = _with_critical_ratio(critical_ratio_override)
    try:
        events = replay_corpus(root, config=config)
    except (OSError, KeyError, ValueError) as e:
        print(f"backtest: {e}", file=sys.stderr)
        return 3
    if not events:
        print(f"backtest: no <event>/tape.csv + labels.csv pairs under {root}", file=sys.stderr)
        return 3
    if as_json:
        print(_dumps({
            "corpus": str(root),
            "tolerance_seconds": DEFAULT_TOLERANCE_SECONDS,
            "events": [e.__dict__ for e in events],
            "labelled": sum(e.labels for e in events),
            "detected": sum(e.detected for e in events),
        }, indent=2))
    else:
        print(format_corpus(events, DEFAULT_TOLERANCE_SECONDS))
    return 0


def _with_critical_ratio(critical_ratio: float) -> DecisionConfig:
    return DecisionConfig(
        critical_liq_ratio=critical_ratio,
        large_event_pct=DEFAULT_CONFIG.large_event_pct,
        large_event_debounce=DEFAULT_CONFIG.large_event_debounce,
        slow_bleed_60s_pct=DEFAULT_CONFIG.slow_bleed_60s_pct,
        slow_bleed_300s_pct=DEFAULT_CONFIG.slow_bleed_300s_pct,
        slow_bleed_debounce=DEFAULT_CONFIG.slow_bleed_debounce,
    )


def format_report(report: BacktestReport) -> str:
    lines = []
    lines.append("=== BACKTEST REPORT ===")
    lines.append(f"  Ticks replayed:   {report.ticks}")
    lines.append(f"  Decisions:        "
                 f"NONE={report.none_count}, ALERT={report.alert_count}, "
                 f"EXECUTE={report.execute_count}")
    if report.rugs_in_labels > 0 or report.recall is not None:
        lines.append("")
        lines.append("=== LABELLED EVENTS ===")
        lines.append(f"  Tolerance:        ±{report.tolerance_seconds:.0f}s")
        lines.append(f"  Rugs in labels:   {report.rugs_in_labels}")
        lines.append(f"  Rugs detected:    {report.rugs_detected}")
        lines.append(f"  False positives:  {report.false_positives}")
        if report.precision is not None:
            lines.append(f"  Precision:        {report.precision:.2%}")
        if report.recall is not None:
            lines.append(f"  Recall:           {report.recall:.2%}")
        if report.f1 is not None:
            lines.append(f"  F1:               {report.f1:.2%}")
        if report.tp_ticks or report.fp_ticks or report.fn_ticks or report.tn_ticks:
            lines.append("")
            lines.append("=== PER-TICK CONFUSION MATRIX ===")
            lines.append(f"  TP / FP:          {report.tp_ticks:>5d}  /  {report.fp_ticks:>5d}")
            lines.append(f"  FN / TN:          {report.fn_ticks:>5d}  /  {report.tn_ticks:>5d}")
            if report.fpr_ticks is not None:
                lines.append(f"  False-pos rate:   {report.fpr_ticks:.2%}")
            if report.tick_precision is not None:
                lines.append(f"  Tick precision:   {report.tick_precision:.2%}")
            if report.tick_recall is not None:
                lines.append(f"  Tick recall:      {report.tick_recall:.2%}")
            if report.tick_specificity is not None:
                lines.append(f"  Specificity:      {report.tick_specificity:.2%}")
    if report.actions:
        lines.append("")
        lines.append("=== ACTIONS (first 10) ===")
        for a in report.actions[:10]:
            lines.append(
                f"  t={a['ts']:>10.0f}  [{a['action']}]  "
                f"liq=${a['liquidity_usd']:,.0f}  {a['reason']}"
            )
        if len(report.actions) > 10:
            lines.append(f"  … +{len(report.actions) - 10} more")
    return "\n".join(lines)


def run_backtest_cli(
    tape_path: str,
    *,
    labels_path: Optional[str] = None,
    critical_ratio_override: Optional[float] = None,
    as_json: bool = False,
) -> int:
    p = Path(tape_path)
    if not p.is_file():
        print(f"backtest: no tape file at {p}", file=sys.stderr)
        return 3
    try:
        tape = _load_tape(p)
    except (OSError, ValueError) as e:
        print(f"backtest: {e}", file=sys.stderr)
        return 3

    labels: Optional[list[tuple[float, str]]] = None
    if labels_path:
        lp = Path(labels_path)
        if not lp.is_file():
            print(f"backtest: no labels file at {lp}", file=sys.stderr)
            return 3
        try:
            labels = _load_labels(lp)
        except (OSError, KeyError, ValueError) as e:
            print(f"backtest: bad labels file: {e}", file=sys.stderr)
            return 3

    config = DEFAULT_CONFIG
    if critical_ratio_override is not None:
        config = _with_critical_ratio(critical_ratio_override)

    report = replay(tape, config=config, labels=labels)

    if as_json:
        print(_dumps({
            "tape": str(p),
            "labels": str(labels_path) if labels_path else None,
            "ticks": report.ticks,
            "decisions": {
                "NONE": report.none_count,
                "ALERT": report.alert_count,
                "EXECUTE": report.execute_count,
            },
            "labels_summary": {
                "rugs_in_labels": report.rugs_in_labels,
                "rugs_detected": report.rugs_detected,
                "false_positives": report.false_positives,
                "precision": report.precision,
                "recall": report.recall,
                "f1": report.f1,
                "tp_ticks": report.tp_ticks,
                "fp_ticks": report.fp_ticks,
                "fn_ticks": report.fn_ticks,
                "tn_ticks": report.tn_ticks,
                "fpr_ticks": report.fpr_ticks,
                "tolerance_seconds": report.tolerance_seconds,
            },
            "actions": report.actions,
        }, indent=2, default=str))
    else:
        print(format_report(report))

    return 0
