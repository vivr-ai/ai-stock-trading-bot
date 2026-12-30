"""Exception-only notifications (adapter only; NOT configured or activated).

Severity policy (reviewer, 30 Dec):
  CRITICAL         potential broker exposure, unprotected position, duplicate
                   sell, unknown broker state, failed cleanup with unresolved
                   exposure -> immediate Telegram + Healthchecks /fail.
  ACTION_REQUIRED  test failed or blocked, but the system is confirmed flat,
                   paused and safe -> queued; delivered at the next reasonable
                   waking time (07:00-21:00 Australia/Brisbane).
  PASS             no notification; the evidence report is saved.

Healthchecks (dead-man): /start when a run begins, a plain ping on progress
and at the end, /fail with a reason on CRITICAL. If the orchestrator dies or
stalls, Healthchecks alerts through its own channel - independent of this
process, Railway and Telegram code.
Secrets (bot token, check URL) are never logged or put in messages.
"""
from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Callable, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
CRITICAL, ACTION_REQUIRED, PASS = "CRITICAL", "ACTION_REQUIRED", "PASS"
BRISBANE = ZoneInfo("Australia/Brisbane")
WAKING = (time(7, 0), time(21, 0))


@dataclass
class Message:
    severity: str
    batch_id: str
    scenario_id: str
    what: str
    safely_stopped: bool
    broker_state: str          # e.g. "flat, 0 open orders" or "1 VZ, stop working"
    action_required: str
    evidence_ref: str

    def text(self) -> str:
        head = "🚨 CRITICAL" if self.severity == CRITICAL else "⚠️ ACTION REQUIRED"
        return (f"{head} — staging test {self.batch_id}/{self.scenario_id}\n"
                f"What happened: {self.what}\n"
                f"System safely stopped: {'yes' if self.safely_stopped else 'NO'}\n"
                f"Broker (paper *****N70Z): {self.broker_state}\n"
                f"Action: {self.action_required}\n"
                f"Evidence: {self.evidence_ref}")


def _post(url: str, data: bytes, timeout: float = 8.0) -> int:
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


class Notifier:
    """enabled=False (the Phase 2 default) records messages but sends nothing."""

    def __init__(self, telegram_token: str = "", telegram_chat: str = "", healthcheck_url: str = "",
                 enabled: bool = False, post: Callable[[str, bytes], int] = _post,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._tg_token, self._tg_chat = telegram_token, telegram_chat
        self._hc = (healthcheck_url or "").rstrip("/")
        self.enabled = enabled
        self._post = post
        self._now = now
        self.sent: List[Message] = []
        self.queued: List[Message] = []

    # ---- policy -------------------------------------------------------------------
    def report(self, msg: Message) -> str:
        """Returns what was done: 'sent', 'queued', 'skipped' (PASS) or 'disabled'."""
        if msg.severity == PASS:
            return "skipped"
        if msg.severity == ACTION_REQUIRED and not self._waking():
            self.queued.append(msg)
            return "queued"
        return self._deliver(msg)

    def critical(self, msg: Message) -> dict:
        """CRITICAL on both channels. Returns what was ACTUALLY delivered; disabled or
        unconfigured channels count as not delivered."""
        self.sent.append(msg)
        if not self.enabled:
            logger.critical("NOTIFY (disabled - NOT delivered) CRITICAL %s/%s: %s", msg.batch_id, msg.scenario_id,
                            msg.what)
            return {"telegram": False, "healthchecks": False}
        tg = self._telegram(msg.text())
        hc = self.hc_fail(f"{msg.scenario_id}: {msg.what}")
        return {"telegram": tg, "healthchecks": hc}

    def flush_queue(self) -> int:
        if not self._waking():
            return 0
        n = 0
        while self.queued:
            self._deliver(self.queued.pop(0))
            n += 1
        return n

    def _waking(self) -> bool:
        local = self._now().astimezone(BRISBANE).time()
        return WAKING[0] <= local < WAKING[1]

    def _deliver(self, msg: Message) -> str:
        self.sent.append(msg)
        if not self.enabled:
            logger.warning("NOTIFY (disabled) %s %s/%s: %s", msg.severity, msg.batch_id, msg.scenario_id, msg.what)
            return "disabled"
        ok = self._telegram(msg.text())
        if msg.severity == CRITICAL:
            self.hc_fail(f"{msg.scenario_id}: {msg.what}")
        if not ok:
            # Telegram down: Healthchecks /fail is the independent fallback channel.
            self.hc_fail(f"telegram failed; {msg.severity} {msg.scenario_id}: {msg.what}")
        return "sent" if ok else "fallback"

    def _telegram(self, text: str) -> bool:
        if not (self._tg_token and self._tg_chat):
            return False
        url = f"https://api.telegram.org/bot{self._tg_token}/sendMessage"
        try:
            st = self._post(url, urllib.parse.urlencode({"chat_id": self._tg_chat, "text": text}).encode())
            return st == 200
        except Exception as exc:  # noqa: BLE001
            logger.warning("Telegram send failed: %s", type(exc).__name__)   # never log the URL (token)
            return False

    # ---- Healthchecks dead-man ------------------------------------------------------
    def hc_start(self) -> bool:
        return self._hc_ping("/start", b"")

    def hc_ping(self, note: str = "") -> bool:
        return self._hc_ping("", note.encode()[:1000])

    def hc_fail(self, reason: str) -> bool:
        return self._hc_ping("/fail", reason.encode()[:1000])

    def _hc_ping(self, suffix: str, body: bytes) -> bool:
        if not (self.enabled and self._hc):
            return False
        try:
            return self._post(self._hc + suffix, body) == 200
        except Exception as exc:  # noqa: BLE001
            logger.warning("Healthchecks ping failed: %s", type(exc).__name__)
            return False
