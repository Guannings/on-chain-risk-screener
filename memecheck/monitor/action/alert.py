"""Alert dispatch — pluggable channels, env-gated.

Phase 2 ships four channels. The console channel is always on. The three
network channels (Telegram, Discord webhook, ntfy) only construct
themselves if the relevant env var is set, so the tool runs out of the
box with zero configuration. None are required.

Environment variables:

  MEMECHECK_TELEGRAM_TOKEN     — bot token from @BotFather
  MEMECHECK_TELEGRAM_CHAT_ID   — target chat id (DM, group, or channel)

  MEMECHECK_DISCORD_WEBHOOK    — full webhook URL from channel Integrations

  MEMECHECK_NTFY_TOPIC         — topic name (https://ntfy.sh/<topic>)
  MEMECHECK_NTFY_SERVER        — optional, defaults to https://ntfy.sh

Network calls go through stdlib urllib via asyncio.run_in_executor so the
async runner is never blocked. No new runtime deps.

Phase 3 will add an EXECUTE-mode wallet-signing action behind a separate
opt-in gate (MEMECHECK_BURNER_KEY env var); the alert channels in this
module never sign anything.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from memecheck.common.format import fmt_usd
from memecheck.monitor.decision import (
    ACTION_ALERT,
    ACTION_EXECUTE,
    KIND_POOL_MISSING,
    KIND_SOURCE_GAP,
    NOTICE_LABELS,
    Decision,
)
from memecheck.monitor.source import LiquidityEvent

_UA = {"User-Agent": "memecheck/0.4 monitor"}


@dataclass(frozen=True)
class DispatchResult:
    channel: str
    ok: bool
    detail: str


def _post(url: str, body: bytes, headers: dict[str, str], timeout: int = 10) -> tuple[bool, str]:
    """Synchronous POST helper. Returns (success, detail)."""
    req = urllib.request.Request(url, data=body, headers={**_UA, **headers}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def label_of(decision: Decision) -> str:
    """ALERT or EXECUTE for an alarm; the notice's own label for news (the all-clear)."""
    return NOTICE_LABELS.get(decision.kind or "", decision.action)


def _format_alert(decision: Decision, event: LiquidityEvent, header: str) -> str:
    parts = [
        f"[{label_of(decision)}] {header}",
    ]
    if decision.reason:
        parts.append(decision.reason)
    m = decision.metrics
    stale = "  (last reading)" if m.get("stale") else ""
    if m.get("stale") and m.get("seconds_since_last_reading") is None:
        parts.append("no reading yet")           # nothing was ever read: there are no figures to show
    elif "seconds_blind" not in m:
        parts.append(
            f"liq={fmt_usd(event.liquidity_usd)}  px=${event.price_usd:.8g}{stale}"
        )
    deltas = []
    if m.get("delta_vs_baseline_pct") is not None:
        deltas.append(f"vs L0 {m['delta_vs_baseline_pct']:+.2f}%")
    if m.get("delta_10s_pct") is not None:
        deltas.append(f"10s {m['delta_10s_pct']:+.2f}%")
    if m.get("delta_60s_pct") is not None:
        deltas.append(f"60s {m['delta_60s_pct']:+.2f}%")
    if m.get("delta_300s_pct") is not None:
        deltas.append(f"5m {m['delta_300s_pct']:+.2f}%")
    if deltas:
        parts.append("  ".join(deltas))
    # Which of the two it is: liquidity taken out (the invariant falls) or a
    # sell-off (the invariant holds and the price falls).
    if m.get("invariant_vs_baseline_pct") is not None and m.get("price_vs_baseline_pct") is not None:
        parts.append(
            f"since start: pool invariant {m['invariant_vs_baseline_pct']:+.1f}%  "
            f"price {m['price_vs_baseline_pct']:+.1f}%"
        )
    return "\n".join(parts)


@dataclass
class _Retry:
    """The channels that still owe a standing alert, and whether a retry is on its way."""

    channels: list[str]
    running: bool = False


class AlertGate:
    """Decides whether an alert goes out now or went out recently enough.

    Feed it EVERY decision, the ones that are no alert included. An alert is
    identified by its (action, kind) pair:

      * the first time a pair is seen, it is sent;
      * while it keeps coming it is sent again every `repeat_seconds`, not on
        every tick (up to 0.7.2 it was every tick: one message per 5 seconds
        for as long as a pool stayed under its floor);
      * once `clear_after` decisions in a row have gone by without it, it is
        forgotten, so the next time it comes it is a new alert and is sent at
        once. A second drop a minute after the first is a second event; a rule
        that flickers on alternate ticks is still the same standing alert.

    repeat_seconds <= 0 sends everything.

    The gate also remembers which channels failed to deliver an alert (`delivered`
    records it, `owed` reads it). Only those channels get a retry, on every poll
    on which the alert still holds. Gap alerts stay open until the runner
    explicitly clears them after consecutive readings.
    """

    def __init__(self, repeat_seconds: float = 300.0, clear_after: int = 3) -> None:
        self._repeat = repeat_seconds
        self._clear_after = clear_after
        self._last_sent: dict[tuple[str, Optional[str]], float] = {}
        self._absent: dict[tuple[str, Optional[str]], int] = {}
        self._held_back: dict[tuple[str, Optional[str]], int] = {}
        self._owed: dict[tuple[str, Optional[str]], _Retry] = {}

    def should_send(self, decision: Decision, now: float) -> bool:
        is_alert = decision.action in (ACTION_ALERT, ACTION_EXECUTE)
        key = (decision.action, decision.kind)
        # every remembered alert that this decision is not has been absent once more
        for other in list(self._last_sent):
            if is_alert and other == key:
                self._absent[other] = 0
                continue
            # Only GapEpisode knows about intervening failed polls. Three
            # scattered readings must not clear an outage before its all-clear.
            if other[1] in (KIND_SOURCE_GAP, KIND_POOL_MISSING):
                continue
            self._absent[other] = self._absent.get(other, 0) + 1
            if self._absent[other] >= self._clear_after:
                self.forget(*other)
        if not is_alert:
            return False
        if self._repeat <= 0:
            return True
        last = self._last_sent.get(key)
        if last is not None and now - last < self._repeat:
            self._held_back[key] = self._held_back.get(key, 0) + 1
            return False
        self._last_sent[key] = now
        self._absent[key] = 0
        return True

    def held_back(self, decision: Decision) -> int:
        """How many ticks of this alert were not sent since it last went out. Resets the count."""
        return self._held_back.pop((decision.action, decision.kind), 0)

    def forget(self, action: str, kind: Optional[str]) -> None:
        """Drop an alert, so that the next time it comes it is new and is sent at once."""
        key = (action, kind)
        self._last_sent.pop(key, None)
        self._absent.pop(key, None)
        self._held_back.pop(key, None)
        self._owed.pop(key, None)

    def delivered(
        self, decision: Decision, results: Iterable[DispatchResult], retry: Optional[_Retry] = None,
    ) -> None:
        """Record what the channels did with this alert. Those that failed still owe it.

        `retry` is the retry these results belong to, when they come from one. A
        result that arrives after the alert was forgotten, or after a regular
        repeat replaced the debt, changes nothing.
        """
        key = (decision.action, decision.kind)
        if retry is not None and self._owed.get(key) is not retry:
            return
        failed = sorted({r.channel for r in results if not r.ok})
        if failed and self._repeat > 0:      # with no repeat time every alert tick is a full send already
            self._owed[key] = _Retry(failed)
        else:
            self._owed.pop(key, None)

    def owed(self, decision: Decision) -> list[str]:
        """Channels that have not delivered this standing alert yet."""
        retry = self._owed.get((decision.action, decision.kind))
        return list(retry.channels) if retry else []

    def take_retry(self, decision: Decision) -> Optional[_Retry]:
        """The retry to start on this poll, or None.

        A channel that failed is tried again on EVERY poll on which the alert still
        holds, as it was up to 0.7.2 (which sent the whole alert on every tick). A
        wait between tries was tried and taken out: with a channel down for 19
        seconds and an alert that held for 26, the third try came too late and the
        alert was never delivered. One retry per alert is on its way at a time.
        """
        retry = self._owed.get((decision.action, decision.kind))
        if retry is None or retry.running:
            return None
        retry.running = True
        return retry


# ----------------------------- channels ----------------------------------


class AlertChannel:
    name: str = "abstract"

    def send_sync(self, decision: Decision, event: LiquidityEvent, header: str) -> DispatchResult:
        raise NotImplementedError


class ConsoleAlertChannel(AlertChannel):
    name = "console"

    def send_sync(self, decision: Decision, event: LiquidityEvent, header: str) -> DispatchResult:
        body = _format_alert(decision, event, header)
        # All alerts go to stderr so stdout stays usable for tick logs / piping.
        sys.stderr.write("\n" + "=" * 60 + "\n" + body + "\n" + "=" * 60 + "\n")
        sys.stderr.flush()
        return DispatchResult(channel=self.name, ok=True, detail="stderr")


class TelegramAlertChannel(AlertChannel):
    name = "telegram"

    def __init__(self, token: str, chat_id: str) -> None:
        self._token = token
        self._chat_id = chat_id

    @classmethod
    def from_env(cls) -> Optional["TelegramAlertChannel"]:
        token = os.environ.get("MEMECHECK_TELEGRAM_TOKEN")
        chat_id = os.environ.get("MEMECHECK_TELEGRAM_CHAT_ID")
        if not token or not chat_id:
            return None
        return cls(token=token, chat_id=chat_id)

    def send_sync(self, decision: Decision, event: LiquidityEvent, header: str) -> DispatchResult:
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        payload = {
            "chat_id": self._chat_id,
            "text": _format_alert(decision, event, header),
            "disable_web_page_preview": True,
        }
        body = json.dumps(payload).encode("utf-8")
        ok, detail = _post(url, body, {"Content-Type": "application/json"})
        return DispatchResult(channel=self.name, ok=ok, detail=detail)


class DiscordWebhookAlertChannel(AlertChannel):
    name = "discord"

    def __init__(self, webhook_url: str) -> None:
        self._webhook = webhook_url

    @classmethod
    def from_env(cls) -> Optional["DiscordWebhookAlertChannel"]:
        url = os.environ.get("MEMECHECK_DISCORD_WEBHOOK")
        return cls(webhook_url=url) if url else None

    def send_sync(self, decision: Decision, event: LiquidityEvent, header: str) -> DispatchResult:
        payload = {"content": _format_alert(decision, event, header)}
        body = json.dumps(payload).encode("utf-8")
        ok, detail = _post(
            self._webhook, body, {"Content-Type": "application/json"}
        )
        return DispatchResult(channel=self.name, ok=ok, detail=detail)


class NtfyAlertChannel(AlertChannel):
    name = "ntfy"

    def __init__(self, topic: str, server: str = "https://ntfy.sh") -> None:
        self._topic = topic
        self._server = server.rstrip("/")

    @classmethod
    def from_env(cls) -> Optional["NtfyAlertChannel"]:
        topic = os.environ.get("MEMECHECK_NTFY_TOPIC")
        if not topic:
            return None
        server = os.environ.get("MEMECHECK_NTFY_SERVER", "https://ntfy.sh")
        return cls(topic=topic, server=server)

    def send_sync(self, decision: Decision, event: LiquidityEvent, header: str) -> DispatchResult:
        url = f"{self._server}/{urllib.parse.quote(self._topic, safe='')}"
        body = _format_alert(decision, event, header).encode("utf-8")
        priority = "5" if decision.action == ACTION_EXECUTE else "3"
        label = label_of(decision)
        if decision.action == ACTION_EXECUTE:
            tags = "rotating_light"
        else:
            tags = "warning" if label == decision.action else "white_check_mark"
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": f"memecheck {label}",
            "Priority": priority,
            "Tags": tags,
        }
        ok, detail = _post(url, body, headers)
        return DispatchResult(channel=self.name, ok=ok, detail=detail)


# ----------------------------- dispatcher --------------------------------


class AlertDispatcher:
    """Owns a list of AlertChannel instances and fans out alerts to each."""

    def __init__(self, channels: Iterable[AlertChannel]) -> None:
        self._channels: list[AlertChannel] = list(channels)

    @classmethod
    def from_env(cls, *, include_console: bool = True) -> "AlertDispatcher":
        channels: list[AlertChannel] = []
        if include_console:
            channels.append(ConsoleAlertChannel())
        for ctor in (
            TelegramAlertChannel.from_env,
            DiscordWebhookAlertChannel.from_env,
            NtfyAlertChannel.from_env,
        ):
            ch = ctor()
            if ch is not None:
                channels.append(ch)
        return cls(channels=channels)

    @property
    def channel_names(self) -> list[str]:
        return [c.name for c in self._channels]

    async def dispatch(
        self,
        decision: Decision,
        event: LiquidityEvent,
        header: str,
        only: Optional[Iterable[str]] = None,
    ) -> list[DispatchResult]:
        """Send the alert to every channel, in parallel. Returns per-channel results.

        `only` names the channels to send to (the ones a retry is for). A channel
        that raises instead of returning a result has failed to deliver; it does
        not end the watch.
        """
        if decision.action not in (ACTION_ALERT, ACTION_EXECUTE):
            return []
        wanted = None if only is None else set(only)
        channels = [ch for ch in self._channels if wanted is None or ch.name in wanted]
        loop = asyncio.get_running_loop()
        tasks = [
            loop.run_in_executor(None, ch.send_sync, decision, event, header)
            for ch in channels
        ]
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        results: list[DispatchResult] = []
        for ch, outcome in zip(channels, outcomes):
            if isinstance(outcome, DispatchResult):
                results.append(outcome)
            elif isinstance(outcome, Exception):
                results.append(DispatchResult(
                    channel=ch.name, ok=False, detail=f"{type(outcome).__name__}: {outcome}"))
            else:
                raise outcome           # KeyboardInterrupt and the like are not ours to swallow
        return results


class AlertSender:
    """The gate, the channels and the log in one place, for `watch` and `cex-watch`.

      * `offer` shows the gate a decision and sends it when it is due;
      * a channel that failed is tried again on every poll on which the alert
        still holds, in the background, so a slow channel does not hold up the
        next poll;
      * `notice` sends news that is not an alarm (the all-clear) past the gate.

    `stats` is the run's counter object: `messages_sent` counts dispatches to all
    channels, `retries` the ones that went only to channels that had failed.
    """

    def __init__(
        self,
        alerts: Optional[AlertDispatcher],
        *,
        stats: Any,
        audit: Any = None,
        header: str = "",
        repeat_seconds: float = 300.0,
    ) -> None:
        self._alerts = alerts
        self._stats = stats
        self._audit = audit
        self._header = header
        self.gate = AlertGate(repeat_seconds)
        self._tasks: set[asyncio.Task[float]] = set()

    async def finish(self) -> None:
        """Finish in-flight retries before the runner reports totals and closes the log."""
        if self._tasks:
            await asyncio.gather(*self._tasks)
            self._tasks.clear()

    async def offer(
        self, decision: Decision, event: LiquidityEvent, now: float, tick: int
    ) -> Optional[float]:
        """Return time spent waiting for a full dispatch. Retries do not delay polling."""
        for done in [task for task in self._tasks if task.done()]:
            self._tasks.remove(done)
            done.result()  # surface unexpected errors, including audit failures
        fire = self.gate.should_send(decision, now)
        if self._alerts is None or decision.action not in (ACTION_ALERT, ACTION_EXECUTE):
            return None
        if fire:
            return await self._dispatch(decision, event, tick, self.gate.held_back(decision))
        retry = self.gate.take_retry(decision)
        if retry is not None:
            self._tasks.add(asyncio.create_task(self._dispatch(decision, event, tick, 0, retry)))
            await asyncio.sleep(0)  # start the send even when replaying a tape without pauses
        return None

    async def notice(self, decision: Decision, event: LiquidityEvent, tick: int) -> None:
        if self._alerts is not None:
            await self._dispatch(decision, event, tick, 0, gated=False)

    async def _dispatch(
        self,
        decision: Decision,
        event: LiquidityEvent,
        tick: int,
        held_back: int,
        retry: Optional[_Retry] = None,
        gated: bool = True,
    ) -> float:
        assert self._alerts is not None
        started = time.monotonic()
        only = retry.channels if retry else None
        results = await self._alerts.dispatch(decision, event, self._header, only=only)
        took = time.monotonic() - started
        if only is None:
            self._stats.messages_sent += 1
        else:
            self._stats.retries += 1
        if gated:
            self.gate.delivered(decision, results, retry)
        if self._audit is not None:
            record: dict[str, Any] = {
                "tick": tick,
                "action": decision.action,
                "rule": decision.kind,     # not "kind": that key is the record's own type
                "not_sent_since_last": held_back,
                "results": [
                    {"channel": r.channel, "ok": r.ok, "detail": r.detail}
                    for r in results
                ],
            }
            if only is not None:
                record["retry_for"] = list(only)
            self._audit.write("dispatch", record)
        return took
