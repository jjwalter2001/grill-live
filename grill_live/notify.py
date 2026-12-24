"""Telegram delivery: a single-shot sender and a persistent retrying outbox."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from grill_live.alerts import fmt_dur
from grill_live.storage import Storage

logger = logging.getLogger(__name__)

# httpx logs every request URL at INFO, and the Telegram URL contains the bot token.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"
# Bad request, bad token, blocked bot, unknown bot: sending the same thing again cannot help.
PERMANENT_STATUS_CODES = frozenset({400, 401, 403, 404})

RETRY_DELAYS_SECONDS = (5.0, 15.0, 60.0)
MAX_ALERT_AGE_SECONDS = 12 * 3600
LATE_NOTE_AFTER_SECONDS = 120


@dataclass(frozen=True)
class SendResult:
    ok: bool
    error: str | None = None
    permanent: bool = False
    retry_after: float | None = None


def _body(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _retry_after(body: dict[str, Any], resp: httpx.Response) -> float | None:
    params = body.get("parameters")
    candidates = (
        params.get("retry_after") if isinstance(params, dict) else None,
        resp.headers.get("Retry-After"),
    )
    for raw in candidates:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value >= 0:
            return value
    return None


class TelegramNotifier:
    """Sends one message per call. Errors never include the request URL, which holds the token."""

    def __init__(
        self,
        bot_token: str = "",
        chat_id: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self._transport = transport

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    async def send(self, text: str) -> SendResult:
        if not self.configured:
            return SendResult(False, "Telegram bot token or chat ID is not configured", permanent=True)
        url = TELEGRAM_API.format(token=self.bot_token)
        try:
            async with httpx.AsyncClient(timeout=10.0, transport=self._transport) as client:
                resp = await client.post(url, json={"chat_id": self.chat_id, "text": text})
        except Exception as exc:
            # Only the type: the text of some httpx errors contains the URL.
            return SendResult(False, f"Could not reach Telegram ({type(exc).__name__})")
        if resp.is_success:
            return SendResult(True)
        body = _body(resp)
        error = f"Telegram returned HTTP {resp.status_code}"
        if body.get("description"):
            error += f": {body['description']}"
        return SendResult(
            False,
            error,
            permanent=resp.status_code in PERMANENT_STATUS_CODES,
            retry_after=_retry_after(body, resp) if resp.status_code == 429 else None,
        )


class AlertOutbox:
    """Records alerts in SQLite and delivers them until Telegram accepts, refuses or they are too old.

    Undelivered alerts are kept in the database, so they survive a restart.
    """

    def __init__(self, storage: Storage, notifier: TelegramNotifier) -> None:
        self.storage = storage
        self.notifier = notifier
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._failures = 0

    @property
    def configured(self) -> bool:
        return self.notifier.configured

    def add(self, cook_id: int | None, key: str, message: str, ts: float) -> bool:
        """Queue an alert once per cook and key. Returns False when it was already recorded."""
        delivery = "pending" if self.configured else "skipped"
        added = self.storage.record_alert(cook_id, key, message, ts=ts, delivery=delivery)
        if added:
            self._wake.set()
        return added

    def start(self) -> None:
        if self._task is None and self.configured:
            self._task = asyncio.create_task(self._run(), name="alert-outbox")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while True:
            self._wake.clear()
            try:
                retry_in = await self.deliver_pending()
            except Exception:
                logger.exception("Alert delivery failed unexpectedly")
                retry_in = RETRY_DELAYS_SECONDS[-1]
            if retry_in is None:
                await self._wake.wait()
            else:
                await asyncio.sleep(retry_in)

    async def deliver_pending(self, now: float | None = None) -> float | None:
        """Send waiting alerts, oldest first. Returns seconds until a retry, or None when none is needed."""
        for alert in self.storage.pending_alerts():
            age = (now if now is not None else time.time()) - alert["ts"]
            if age > MAX_ALERT_AGE_SECONDS:
                logger.warning("Alert %s dropped: undelivered for %s", alert["alertKey"], fmt_dur(age))
                self.storage.set_alert_delivery(alert["id"], "expired")
                continue
            text = alert["message"]
            if age >= LATE_NOTE_AFTER_SECONDS:
                text += f" (Delayed: this was {fmt_dur(age)} ago.)"
            result = await self.notifier.send(text)
            if result.ok:
                self._failures = 0
                self.storage.set_alert_delivery(alert["id"], "sent")
                logger.info("Alert %s sent", alert["alertKey"])
            elif result.permanent:
                logger.warning("Alert %s refused, not retrying: %s", alert["alertKey"], result.error)
                self.storage.set_alert_delivery(alert["id"], "failed")
            else:
                delay = result.retry_after
                if delay is None:
                    delay = RETRY_DELAYS_SECONDS[min(self._failures, len(RETRY_DELAYS_SECONDS) - 1)]
                self._failures += 1
                logger.warning("Alert %s not sent, retrying in %.0fs: %s", alert["alertKey"], delay, result.error)
                return delay
        return None
