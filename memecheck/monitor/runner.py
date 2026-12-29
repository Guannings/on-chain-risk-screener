"""Async monitor runner — wires source → state → decision → audit → alert.

The runner is source-agnostic: anything that yields LiquidityEvents (and
SourceGaps for polls that gave no reading) can drive it.

Loop semantics per tick:
  1. Pull one item from the source.
  2. A reading: append to state, call decider.decide(state) -> Decision.
     A gap: decide_gap(...) -> Decision (ALERT once the source has been
     silent for GAP_ALERT_AFTER polls in a row).
  3. Audit-log it with the decision.
  4. If the decision is ALERT or EXECUTE and the alert gate lets it through,
     fan out to alert channels. The gate sends a new or more severe alert at
     once and repeats one that stays true every `alert_repeat_seconds`.
  5. Print one-line summary to stdout; non-NONE decisions also stand out.

The runner does NOT sign transactions, and nothing in this package does.
"""

from __future__ import annotations

import asyncio
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from memecheck.common.format import fmt_usd
from memecheck.monitor.action.alert import AlertDispatcher, AlertSender
from memecheck.monitor.audit import AuditLogger
from memecheck.monitor.decision import (
    ACTION_ALERT,
    ACTION_EXECUTE,
    ACTION_NONE,
    DEFAULT_CONFIG,
    KIND_EMPTY_BASELINE,
    KIND_POOL_MISSING,
    KIND_SOURCE_GAP,
    Decider,
    Decision,
    DecisionConfig,
    GapEpisode,
    decide_baseline_taken,
    decide_gap,
    decide_noop,
)
from memecheck.monitor.source import (
    DexScreenerPollSource,
    LiquidityEvent,
    LiquiditySource,
    SourceGap,
)
from memecheck.monitor.state import MonitorState

# How often an alert that stays true is sent again, in seconds.
DEFAULT_ALERT_REPEAT_SECONDS: float = 300.0


@dataclass
class RunStats:
    ticks: int = 0                 # readings
    gaps: int = 0                  # polls that gave no reading
    alerts_fired: int = 0          # ticks (or gaps) whose decision was ALERT
    executes_fired: int = 0        # ticks whose decision was EXECUTE
    messages_sent: int = 0         # of those, how many went out to the alert channels
    retries: int = 0               # further tries on channels that had failed to deliver
    started_at: float = field(default_factory=time.time)
    last_event: Optional[LiquidityEvent] = None
    last_decision: Optional[Decision] = None


# What an alert about a gap is formatted with when there has been no reading yet.
_NO_READING = LiquidityEvent(
    ts=0.0, base_reserve=0.0, quote_reserve=0.0, quote_price_usd=0.0,
    liquidity_usd=0.0, price_usd=0.0, source="none",
)


def _fmt_delta(p: Optional[float]) -> str:
    """7-char wide: '+12.34%', '-12.34%', or a centered '·' for not-covered."""
    if p is None:
        return "   ·   "
    return f"{p:+6.2f}%"


def _fmt_price(x: float) -> str:
    """Adaptive price format — bare string, no padding."""
    if x == 0:
        return "$0"
    if x >= 1000:
        return f"${x:,.2f}"            # $67,234.12
    if x >= 1:
        return f"${x:.4f}"             # $791.5500
    if x >= 0.01:
        return f"${x:.6f}"             # $0.014523
    return f"${x:.4g}"                 # $1.234e-05


def _print_tick(tick: int, ev: LiquidityEvent, dec: Decision) -> None:
    """One clean data row. Action label is suppressed for NONE — see _print_alert."""
    print(
        f" {tick:>4d} │"
        f" {fmt_usd(ev.liquidity_usd):>8s} │"
        f" {_fmt_price(ev.price_usd):>10s} │"
        f" {_fmt_delta(dec.metrics.get('delta_vs_baseline_pct'))} │"
        f" {_fmt_delta(dec.metrics.get('delta_10s_pct'))} │"
        f" {_fmt_delta(dec.metrics.get('delta_60s_pct'))} │"
        f" {_fmt_delta(dec.metrics.get('delta_300s_pct'))}"
    )
    if dec.action == ACTION_ALERT:
        sys.stdout.write(
            f"      \033[1;33m⚠ ALERT\033[0m  {dec.reason or ''}\n"
        )
    elif dec.action == ACTION_EXECUTE:
        sys.stdout.write(
            f"      \033[1;31m⛔ EXECUTE\033[0m  {dec.reason or ''}\n"
        )


async def run_monitor(
    source: LiquiditySource,
    *,
    decider: Optional[Decider] = None,
    alerts: Optional[AlertDispatcher] = None,
    audit: Optional[AuditLogger] = None,
    header: str = "",
    max_ticks: Optional[int] = None,
    print_each_tick: bool = True,
    latency_recorder: Optional["object"] = None,
    alert_repeat_seconds: float = DEFAULT_ALERT_REPEAT_SECONDS,
    state: Optional[MonitorState] = None,
) -> RunStats:
    """Drive the monitor loop until cancelled or max_ticks reached.

    Decider, alerts, and audit are all optional. When None:
      - decider → noop (always NONE)
      - alerts → no-op dispatch
      - audit → no-op log

    `max_ticks` counts polls, the ones that gave no reading included, so a run
    with a limit ends even when the source never answers.

    Returns RunStats with final counts and last state.
    """
    stats = RunStats()
    state = state if state is not None else MonitorState()
    _decider = decider  # may be None — fall back to decide_noop below.
    sender = AlertSender(alerts, stats=stats, audit=audit, header=header,
                         repeat_seconds=alert_repeat_seconds)
    episode = GapEpisode()      # a stretch without readings, from its alert to its all-clear
    stream = source.stream()

    async def _send(dec: Decision, ev: LiquidityEvent, now: float, tick: int) -> Optional[float]:
        """Count the decision and offer it to the gate.

        Returns the seconds a dispatch took, or None when nothing was dispatched.
        """
        if dec.action == ACTION_ALERT:
            stats.alerts_fired += 1
        elif dec.action == ACTION_EXECUTE:
            stats.executes_fired += 1
        return await sender.offer(dec, ev, now, tick)

    import time as _time
    try:
        async for ev in stream:
            if isinstance(ev, SourceGap):
                # The source gave no reading. Say so in the log every time, and
                # alert once it has been silent for several polls in a row.
                stats.gaps += 1
                dec = decide_gap(
                    ev.consecutive_failures,
                    ev.error,
                    seconds_since_last_reading=ev.seconds_since_last_reading,
                    pool_missing=ev.pool_missing,
                )
                stats.last_decision = dec
                if audit is not None:
                    audit.write("gap", {
                        "after_tick": stats.ticks,
                        "consecutive_failures": ev.consecutive_failures,
                        "pool_missing": ev.pool_missing,
                        "seconds_since_last_reading": ev.seconds_since_last_reading,
                        "error": ev.error,
                        "decision": {"action": dec.action, "reason": dec.reason},
                    })
                alerted = dec.action != ACTION_NONE
                episode.failed_poll(ev.consecutive_failures, ev.seconds_since_last_reading, alerted)
                if alerted:
                    # The first and second failed poll of a run are on the way to the
                    # alert, not an absence of it, so only the alert itself is shown to
                    # the gate: a source that fails three times, answers once and fails
                    # again is one standing alert, not a new one on every cycle.
                    if print_each_tick:
                        sys.stdout.write(f"      \033[1;33m⚠ ALERT\033[0m  {dec.reason or ''}\n")
                    await _send(dec, stats.last_event or _NO_READING, ev.ts, stats.ticks)
                if max_ticks is not None and stats.ticks + stats.gaps >= max_ticks:
                    break
                continue

            started_empty = state.baseline is not None and state.baseline.liquidity_usd <= 0
            stats.ticks += 1
            stats.last_event = ev
            state.add(ev)

            # News that ends a standing alert. Each one also makes the gate forget
            # that alert, so that if it comes back it is sent at once: "readings
            # resumed" must never be the last word about a source that failed again.
            notices: list[Decision] = []
            resumed = episode.reading()
            if resumed is not None:
                sender.gate.forget(ACTION_ALERT, KIND_SOURCE_GAP)
                sender.gate.forget(ACTION_ALERT, KIND_POOL_MISSING)
                notices.append(resumed)
            if started_empty and ev.liquidity_usd > 0:
                # The watch began on an empty pool; MonitorState has just taken this
                # reading as its baseline.
                sender.gate.forget(ACTION_ALERT, KIND_EMPTY_BASELINE)
                notices.append(decide_baseline_taken(ev.liquidity_usd))
            for note in notices:
                if print_each_tick:
                    sys.stdout.write(f"      \033[1;32m✓\033[0m  {note.reason}\n")
                await sender.notice(note, ev, stats.ticks)

            _t_decide_start = _time.monotonic()
            dec = _decider.decide(state) if _decider is not None else decide_noop(state)
            _decide_s = _time.monotonic() - _t_decide_start
            stats.last_decision = dec

            if audit is not None:
                audit.write("tick", {
                    "tick": stats.ticks,
                    "event": {
                        "ts": ev.ts,
                        "liquidity_usd": ev.liquidity_usd,
                        "price_usd": ev.price_usd,
                        "base_reserve": ev.base_reserve,
                        "quote_reserve": ev.quote_reserve,
                        "quote_price_usd": ev.quote_price_usd,
                        "source": ev.source,
                    },
                    "decision": {
                        "action": dec.action,
                        "kind": dec.kind,
                        "reason": dec.reason,
                        "metrics": dec.metrics,
                    },
                })

            if print_each_tick:
                _print_tick(stats.ticks, ev, dec)

            _dispatch_s = await _send(dec, ev, ev.ts, stats.ticks)

            if latency_recorder is not None:
                from memecheck.common.latency import LatencySample
                latency_recorder.add(LatencySample(  # type: ignore[attr-defined]
                    tick=stats.ticks,
                    fetch_s=ev.fetch_duration_s,
                    decide_s=_decide_s,
                    dispatch_s=_dispatch_s,
                    total_s=ev.fetch_duration_s + _decide_s + (_dispatch_s or 0.0),
                ))

            if max_ticks is not None and stats.ticks + stats.gaps >= max_ticks:
                break
    except asyncio.CancelledError:
        pass
    finally:
        await sender.finish()
    return stats


def state_for_interval(interval: float) -> MonitorState:
    """A reading buffer long enough for the 5-minute rule at this polling interval.

    The rule looks for a reading between 300 and 600 seconds old. 512 readings
    cover that at the default 5 seconds; at a fraction of a second they would not.
    """
    needed = int(700.0 / interval) + 8 if interval > 0 else 512
    return MonitorState(buffer_size=max(512, needed))


# ----------------------------- CLI entry --------------------------------


def _print_header(pool_repr: str, channel_names: list[str], audit_path: Optional[Path]) -> None:
    print(f"\n########## memecheck watch — {pool_repr} ##########")
    print(f"alert channels: {', '.join(channel_names) if channel_names else '(none)'}")
    if audit_path is not None:
        print(f"audit log: {audit_path}")
    print()  # blank line before the table
    # Widths match _print_tick exactly:  4 / 8 / 10 / 7 / 7 / 7 / 7
    print(
        f" {'#':>4s} │"
        f" {'liq':>8s} │"
        f" {'price':>10s} │"
        f" {'vs L0':>7s} │"
        f" {'Δ 10s':>7s} │"
        f" {'Δ 60s':>7s} │"
        f" {'Δ 5m':>7s}"
    )
    # Header rule.  ─ between columns, ┼ at the junctions.
    print(
        "─────┼──────────┼────────────┼─────────┼─────────┼─────────┼─────────"
    )


def run_watch_cli(
    address: str,
    *,
    forced_chain: Optional[str],
    interval: float,
    max_ticks: Optional[int],
    audit_enabled: bool = True,
    audit_dir: Optional[Path] = None,
    config: DecisionConfig = DEFAULT_CONFIG,
    latency_log: Optional[Path] = None,
    alert_repeat_seconds: float = DEFAULT_ALERT_REPEAT_SECONDS,
) -> int:
    """Synchronous CLI entrypoint for `memecheck watch <addr>`."""
    try:
        source = DexScreenerPollSource(
            address,
            interval_seconds=interval,
            forced_chain=forced_chain,
            on_error=lambda msg: print(f"  ! {msg}", file=sys.stderr),
        )
    except (RuntimeError, ValueError) as e:
        print(f"watch: {e}", file=sys.stderr)
        return 3

    # The 10-second rule fires when a drop is seen on `large_event_debounce` ticks
    # in a row, and a tick sees a one-step drop only within 10 s of it. A poll takes
    # its interval plus the request, so the margin is counted at one second.
    if (config.large_event_debounce - 1) * (interval + 1.0) >= 10:
        print(
            f"watch: note — at --interval {interval:g} the 10-second rule may not fire "
            f"(it needs {config.large_event_debounce} readings within 10 s of a drop, and "
            "a poll takes its interval plus the request). The critical floor and the "
            "slow-bleed rule still work.",
            file=sys.stderr,
        )

    decider = Decider(config)
    alerts = AlertDispatcher.from_env(include_console=True)
    audit = AuditLogger.for_run(
        chain=source.pool.chain,
        address=address,
        audit_dir=audit_dir,
        enabled=audit_enabled,
    )
    from memecheck.common.latency import LatencyRecorder
    latency = LatencyRecorder(log_path=latency_log)

    pool_repr = (
        f"{source.pool.base_symbol or '?'}/{source.pool.quote_symbol or '?'} "
        f"on {source.pool.chain} via {source.pool.dex_id or '?'} "
        f"({source.pool.pair_address})"
    )
    _print_header(pool_repr, alerts.channel_names, audit.path)

    if audit.enabled:
        audit.write("start", {
            "address": address,
            "chain": source.pool.chain,
            "pair_address": source.pool.pair_address,
            "dex_id": source.pool.dex_id,
            "base_symbol": source.pool.base_symbol,
            "quote_symbol": source.pool.quote_symbol,
            "interval_seconds": interval,
            "alert_repeat_seconds": alert_repeat_seconds,
            "config": {
                "critical_liq_ratio": config.critical_liq_ratio,
                "large_event_pct": config.large_event_pct,
                "large_event_debounce": config.large_event_debounce,
                "slow_bleed_60s_pct": config.slow_bleed_60s_pct,
                "slow_bleed_300s_pct": config.slow_bleed_300s_pct,
                "slow_bleed_debounce": config.slow_bleed_debounce,
            },
            "alert_channels": alerts.channel_names,
        })

    async def _main() -> RunStats:
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        def _stop() -> None:
            stop_event.set()

        try:
            loop.add_signal_handler(signal.SIGINT, _stop)
            loop.add_signal_handler(signal.SIGTERM, _stop)
        except (NotImplementedError, AttributeError):
            pass

        monitor_task = asyncio.create_task(
            run_monitor(
                source,
                decider=decider,
                alerts=alerts,
                audit=audit,
                header=pool_repr,
                max_ticks=max_ticks,
                latency_recorder=latency,
                alert_repeat_seconds=alert_repeat_seconds,
                state=state_for_interval(interval),
            )
        )
        stop_task = asyncio.create_task(stop_event.wait())
        done, _pending = await asyncio.wait(
            [monitor_task, stop_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_task in done and not monitor_task.done():
            monitor_task.cancel()
            try:
                await monitor_task
            except asyncio.CancelledError:
                pass
        return monitor_task.result() if monitor_task.done() and not monitor_task.cancelled() else RunStats()

    stats = RunStats()
    try:
        stats = asyncio.run(_main())
    except KeyboardInterrupt:
        print("\nstopped.", file=sys.stderr)
    finally:
        if audit.enabled:
            audit.write("stop", {
                "ticks": stats.ticks,
                "gaps": stats.gaps,
                "messages_sent": stats.messages_sent,
                "retries": stats.retries,
            })
            audit.close()
    print(
        f"\nstopped after {stats.ticks} tick(s) and {stats.gaps} failed poll(s): "
        f"{stats.alerts_fired} alert tick(s), {stats.executes_fired} execute tick(s), "
        f"{stats.messages_sent} message(s) sent"
        + (f", {stats.retries} further tr{'ies' if stats.retries != 1 else 'y'} on a channel that had failed"
           if stats.retries else "")
        + ".",
        file=sys.stderr,
    )
    if latency.count > 0:
        print(latency.format_summary(), file=sys.stderr)
    return 0
