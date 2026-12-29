"""Async runner for `cex-watch` — polls a CEX perp, prints a tick row, and
alerts on funding extremes, basis blowouts, and OI drops.

Uses the same MonitorState / Decider / alert machinery as the DEX watcher
where possible; the decision rules and event shape are CEX-specific.
"""

from __future__ import annotations

import asyncio
import signal
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Optional

from memecheck.common.cex_health import (
    BASIS_BLOWOUT_PCT,
    ELEVATED_FUNDING_PER_8H_PCT,
    EXTREME_FUNDING_PER_8H_PCT,
)
from memecheck.common.format import held, raw_measure
from memecheck.monitor.action.alert import AlertDispatcher, AlertSender
from memecheck.monitor.audit import AuditLogger
from memecheck.monitor.cex_source import CexPerpEvent, CexPerpPollSource
from memecheck.monitor.decision import (
    ACTION_ALERT,
    ACTION_EXECUTE,
    ACTION_NONE,
    KIND_SOURCE_GAP,
    Decision,
    GapEpisode,
    decide_gap,
)
from memecheck.monitor.source import LiquidityEvent, SourceGap


# How much an OI drop counts as a flag.
OI_DROP_FLAG_PCT: float = 20.0    # >= 20% drop vs baseline triggers ALERT


@dataclass
class CexRunStats:
    ticks: int = 0                 # readings
    gaps: int = 0                  # polls that gave no reading
    alerts_fired: int = 0          # ticks (or gaps) whose decision was ALERT
    executes_fired: int = 0
    messages_sent: int = 0         # of those, how many went out to the alert channels
    retries: int = 0               # further tries on channels that had failed to deliver
    started_at: float = field(default_factory=time.time)
    last_event: Optional[CexPerpEvent] = None
    last_decision: Optional[Decision] = None


@dataclass
class CexState:
    """Rolling state specific to a CEX perp — different signals than DEX."""

    history: Deque[CexPerpEvent] = field(default_factory=lambda: deque(maxlen=512))
    baseline: Optional[CexPerpEvent] = None

    def add(self, ev: CexPerpEvent) -> None:
        if self.baseline is None:
            self.baseline = ev
        self.history.append(ev)

    @property
    def current(self) -> Optional[CexPerpEvent]:
        return self.history[-1] if self.history else None

    def oi_delta_pct(self) -> Optional[float]:
        cur = self.current
        if cur is None or self.baseline is None:
            return None
        base = self.baseline.open_interest_usd
        if base is None or base <= 0 or cur.open_interest_usd is None:
            return None
        # Either figure can be infinite (an open interest of 1e999). The result is
        # then infinite, or nothing at all (infinity over infinity), as in 0.7.2.
        return raw_measure((cur.open_interest_usd / base - 1.0) * 100.0)


def _decide_cex(state: CexState, side: Optional[str] = None) -> Decision:
    """Side-aware decision over CEX perp state.

    Rules (simple for v1; debounce can come later):
      - Funding extreme (|funding_8h| >= 0.05%): ALERT
      - Funding direction unfavorable vs side at elevated level: ALERT
      - Basis blowout (|basis_pct| >= 0.5%): ALERT
      - OI dropped >= 20% vs baseline (positioning unwind): ALERT
    """
    metrics: dict[str, Any] = {}
    cur = state.current
    if cur is None:
        return Decision(action=ACTION_NONE, reason=None, metrics=metrics)

    metrics["mark"] = cur.mark
    metrics["funding_per_8h_pct"] = cur.funding_per_8h_pct
    metrics["basis_pct"] = cur.basis_pct
    metrics["open_interest_usd"] = held(cur.open_interest_usd)
    oi_delta = state.oi_delta_pct()         # compared as it is; shown held within a printable range
    metrics["oi_delta_pct"] = held(oi_delta)

    reasons: list[str] = []
    kinds: list[str] = []   # which rules fired; the alert gate tells alerts apart by it

    f = cur.funding_per_8h_pct
    if f is not None and abs(f) >= EXTREME_FUNDING_PER_8H_PCT:
        reasons.append(
            f"funding {f:+.3f}%/8h ({f*3*365:+.0f}% a year, not compounded) is extreme"
        )
        kinds.append("funding_extreme")

    if f is not None and side and abs(f) >= ELEVATED_FUNDING_PER_8H_PCT:
        if side == "long" and f > 0:
            reasons.append(
                f"long pays {f*3:+.3f}%/day (elevated funding headwind)"
            )
            kinds.append("funding_against_side")
        elif side == "short" and f < 0:
            reasons.append(
                f"short pays {-f*3:+.3f}%/day (elevated funding headwind)"
            )
            kinds.append("funding_against_side")

    b = cur.basis_pct
    if b is not None and abs(b) >= BASIS_BLOWOUT_PCT:
        kind = "premium" if b > 0 else "discount"
        reasons.append(f"basis {b:+.2f}% {kind} (mean-reversion risk)")
        kinds.append(f"basis_{kind}")

    if oi_delta is not None and oi_delta <= -OI_DROP_FLAG_PCT:
        reasons.append(
            f"open interest dropped {held(oi_delta):.0f}% vs baseline (positioning unwind)"
        )
        kinds.append("oi_drop")

    if reasons:
        return Decision(
            action=ACTION_ALERT,
            reason="; ".join(reasons),
            metrics=metrics,
            kind="+".join(kinds),
        )
    return Decision(action=ACTION_NONE, reason=None, metrics=metrics)


def _fmt_pct(p: Optional[float]) -> str:
    """Always 7 chars wide. Centered dot when None, signed % otherwise."""
    if p is None:
        return "   ·   "       # 3 + 1 + 3 = 7 chars
    return f"{p:+6.3f}%"        # "+0.001%" / "-12.345%" / " +0.000%" = 7 chars


def _fmt_usd_short(x: Optional[float]) -> str:
    """Always 8 chars wide. Adaptive K/M/B suffix."""
    if x is None:
        return "   ·    "       # 8 chars
    if abs(x) >= 1e9:
        return f"${x/1e9:>6.2f}B"   # "$  1.20B" = 8
    if abs(x) >= 1e6:
        return f"${x/1e6:>6.2f}M"   # "$ 12.06M" = 8
    if abs(x) >= 1e3:
        return f"${x/1e3:>6.2f}K"   # "$  1.50K" = 8
    return f"${x:>7.2f}"            # "$1234.56" = 8


def _fmt_mark(x: float) -> str:
    """Adaptive price formatter, right-padded to 11 chars to match header."""
    if x == 0:
        s = "$0"
    elif x >= 1000:
        s = f"${x:,.2f}"            # $67,234.12
    elif x >= 1:
        s = f"${x:.4f}"             # $1.1691
    elif x >= 0.01:
        s = f"${x:.6f}"             # $0.014523
    else:
        s = f"${x:.4g}"             # $1.234e-05
    return s.rjust(11)              # right-align in 11-char column


def _print_cex_header(symbol: str, side: Optional[str], channels: list[str], audit_path: Optional[Path]) -> None:
    side_label = f" ({side.upper()})" if side else ""
    print(f"\n########## memecheck cex-watch — {symbol} perp{side_label} ##########")
    print(f"alert channels: {', '.join(channels) if channels else '(none)'}")
    if audit_path is not None:
        print(f"audit log: {audit_path}")
    print()
    # Column widths match _print_cex_tick exactly: 4 / 11 / 7 / 7 / 8 / 8 / 7
    print(
        f" {'#':>4s} │ {'mark':>11s} │ {'fund/8h':>7s} │ {'basis':>7s} │"
        f" {'vol 24h':>8s} │ {'OI':>8s} │ {'ΔOI':>7s} │ action"
    )
    print(
        "──────┼─────────────┼─────────┼─────────┼──────────┼──────────┼─────────┼────────"
    )


def _print_cex_tick(tick: int, ev: CexPerpEvent, dec: Decision) -> None:
    if dec.action == ACTION_EXECUTE:
        tag = "\033[1;31m[EXECUTE]\033[0m"
    elif dec.action == ACTION_ALERT:
        tag = "\033[1;33m[ALERT]\033[0m"
    else:
        tag = ""
    print(
        f" {tick:>4d} │ "
        f"{_fmt_mark(ev.mark)} │ "
        f"{_fmt_pct(ev.funding_per_8h_pct)} │ "
        f"{_fmt_pct(ev.basis_pct)} │ "
        f"{_fmt_usd_short(ev.vol_24h_usd)} │ "
        f"{_fmt_usd_short(held(ev.open_interest_usd))} │ "
        f"{_fmt_pct(dec.metrics.get('oi_delta_pct'))} │ "
        f"{tag}"
    )


# What an alert about a gap is formatted with when there has been no reading yet.
_NO_READING = LiquidityEvent(
    ts=0.0, base_reserve=0.0, quote_reserve=0.0, quote_price_usd=0.0,
    liquidity_usd=0.0, price_usd=0.0, source="none",
)


def _ce_to_le(ev: CexPerpEvent) -> LiquidityEvent:
    """Adapt CexPerpEvent → LiquidityEvent so the existing alert dispatcher
    (which expects LiquidityEvent) can format the message."""
    return LiquidityEvent(
        ts=ev.ts,
        base_reserve=0.0,
        quote_reserve=0.0,
        quote_price_usd=1.0,
        liquidity_usd=held(ev.open_interest_usd) or 0.0,
        price_usd=ev.mark,
        source=ev.source,
    )


async def run_cex_monitor(
    source: CexPerpPollSource,
    *,
    side: Optional[str] = None,
    alerts: Optional[AlertDispatcher] = None,
    audit: Optional[AuditLogger] = None,
    header: str = "",
    max_ticks: Optional[int] = None,
    print_each_tick: bool = True,
    alert_repeat_seconds: float = 300.0,
) -> CexRunStats:
    stats = CexRunStats()
    state = CexState()
    sender = AlertSender(alerts, stats=stats, audit=audit, header=header,
                         repeat_seconds=alert_repeat_seconds)
    episode = GapEpisode()      # a stretch without readings, from its alert to its all-clear

    async def _send(dec: Decision, shown: LiquidityEvent, now: float) -> None:
        """Count the decision and offer it to the gate."""
        if dec.action == ACTION_ALERT:
            stats.alerts_fired += 1
        elif dec.action == ACTION_EXECUTE:
            stats.executes_fired += 1
        await sender.offer(dec, shown, now, stats.ticks)

    try:
        async for ev in source.stream():
            if isinstance(ev, SourceGap):
                # No reading from the exchange. Logged every time; an alert once
                # it has been silent for several polls in a row.
                stats.gaps += 1
                dec = decide_gap(
                    ev.consecutive_failures,
                    ev.error,
                    seconds_since_last_reading=ev.seconds_since_last_reading,
                    what="contract",
                )
                stats.last_decision = dec
                if audit is not None:
                    audit.write("gap", {
                        "after_tick": stats.ticks,
                        "consecutive_failures": ev.consecutive_failures,
                        "seconds_since_last_reading": ev.seconds_since_last_reading,
                        "error": ev.error,
                        "decision": {"action": dec.action, "reason": dec.reason},
                    })
                alerted = dec.action == ACTION_ALERT
                episode.failed_poll(ev.consecutive_failures, ev.seconds_since_last_reading, alerted)
                if alerted:
                    # Only the alert is shown to the gate; the first two failed polls
                    # of a run are on the way to it, not an absence of it.
                    if print_each_tick:
                        print(f"      \033[1;33m[ALERT]\033[0m {dec.reason}")
                    last = _ce_to_le(stats.last_event) if stats.last_event is not None else _NO_READING
                    await _send(dec, last, ev.ts)
                if max_ticks is not None and stats.ticks + stats.gaps >= max_ticks:
                    break
                continue

            stats.ticks += 1
            stats.last_event = ev
            state.add(ev)
            resumed = episode.reading()
            if resumed is not None:
                # The "no reading" alert is over. The gate forgets it, so that if the
                # exchange goes silent again the alert is new and is sent at once.
                sender.gate.forget(ACTION_ALERT, KIND_SOURCE_GAP)
                if print_each_tick:
                    print(f"      \033[1;32m[OK]\033[0m {resumed.reason}")
                await sender.notice(resumed, _ce_to_le(ev), stats.ticks)
            dec = _decide_cex(state, side=side)
            stats.last_decision = dec

            if audit is not None:
                audit.write("tick", {
                    "tick": stats.ticks,
                    "event": {
                        "ts": ev.ts,
                        "symbol": ev.symbol,
                        "mark": ev.mark,
                        "funding_per_8h_pct": ev.funding_per_8h_pct,
                        "basis_pct": ev.basis_pct,
                        "vol_24h_usd": ev.vol_24h_usd,
                        "open_interest_usd": held(ev.open_interest_usd),
                    },
                    "decision": {
                        "action": dec.action,
                        "reason": dec.reason,
                        "metrics": dec.metrics,
                    },
                })

            if print_each_tick:
                _print_cex_tick(stats.ticks, ev, dec)

            # A funding or basis alert stays true for hours. It is sent when it
            # appears or changes, then again every `alert_repeat_seconds`. The gate
            # is shown every decision, the quiet ones too: that is how it knows an
            # alert went away.
            await _send(dec, _ce_to_le(ev), ev.ts)

            if max_ticks is not None and stats.ticks + stats.gaps >= max_ticks:
                break
    except asyncio.CancelledError:
        pass
    finally:
        await sender.finish()
    return stats


# ----------------------------- CLI entry --------------------------------


def run_cex_watch_cli(
    symbol: str,
    *,
    side: Optional[str],
    interval: float,
    max_ticks: Optional[int],
    audit_enabled: bool = True,
    audit_dir: Optional[Path] = None,
    alert_repeat_seconds: float = 300.0,
) -> int:
    try:
        source = CexPerpPollSource(
            symbol,
            interval_seconds=interval,
            on_error=lambda msg: print(f"  ! {msg}", file=sys.stderr),
        )
    except (RuntimeError, ValueError) as e:
        print(f"cex-watch: {e}", file=sys.stderr)
        return 3

    alerts = AlertDispatcher.from_env(include_console=True)
    audit = AuditLogger.for_run(
        chain="cex",
        address=source.symbol,
        audit_dir=audit_dir,
        enabled=audit_enabled,
    )
    _print_cex_header(source.symbol, side, alerts.channel_names, audit.path)

    if audit.enabled:
        audit.write("start", {
            "symbol": source.symbol,
            "side": side,
            "interval_seconds": interval,
            "alert_channels": alerts.channel_names,
        })

    async def _main() -> CexRunStats:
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
            run_cex_monitor(
                source,
                side=side,
                alerts=alerts,
                audit=audit,
                header=f"{source.symbol} perp",
                max_ticks=max_ticks,
                alert_repeat_seconds=alert_repeat_seconds,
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
        return monitor_task.result() if monitor_task.done() and not monitor_task.cancelled() else CexRunStats()

    stats = CexRunStats()
    try:
        stats = asyncio.run(_main())
    except KeyboardInterrupt:
        print("\nstopped.", file=sys.stderr)
    finally:
        if audit.enabled:
            audit.write("stop", {
                "ticks": stats.ticks, "gaps": stats.gaps, "messages_sent": stats.messages_sent,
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
    return 0
