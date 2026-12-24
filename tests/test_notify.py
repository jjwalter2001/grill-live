"""Telegram sending and the retrying alert outbox. Uses a mock transport, never the network."""

import asyncio
import logging

import httpx
import pytest

from grill_live import notify
from grill_live.notify import MAX_ALERT_AGE_SECONDS, AlertOutbox, TelegramNotifier
from grill_live.storage import Storage

TOKEN = "123456:made-up-token"


class FakeTelegram:
    """Answers each request with the next scripted status (or exception), then 200."""

    def __init__(self, *script) -> None:
        self.script = list(script)
        self.texts: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        step = self.script.pop(0) if self.script else httpx.Response(200, json={"ok": True})
        if isinstance(step, Exception):
            raise step
        if step.is_success:
            self.texts.append(httpx.Response(200, content=request.content).json()["text"])
        return step

    def notifier(self) -> TelegramNotifier:
        return TelegramNotifier(TOKEN, "42", transport=httpx.MockTransport(self))


@pytest.fixture
def storage():
    s = Storage(":memory:")
    yield s
    s.close()


def _delivery(storage: Storage) -> dict[str, str]:
    return {a["alertKey"]: a["delivery"] for a in storage.list_alerts()}


@pytest.mark.parametrize(
    "step",
    [
        httpx.Response(401, json={"ok": False, "description": "Unauthorized"}),
        httpx.Response(502, text="bad gateway"),
        httpx.ConnectError(f"cannot connect to https://api.telegram.org/bot{TOKEN}/sendMessage"),
    ],
)
async def test_token_stays_out_of_errors_and_logs(step, storage, caplog):
    caplog.set_level(logging.DEBUG)
    outbox = AlertOutbox(storage, FakeTelegram(step, step).notifier())
    result = await outbox.notifier.send("hello")
    assert result.ok is False
    assert TOKEN not in result.error
    outbox.add(1, "flameout", "Possible flameout", ts=1000.0)
    await outbox.deliver_pending(now=1001.0)
    assert TOKEN not in caplog.text


async def test_token_stays_out_of_the_log_on_success(caplog):
    caplog.set_level(logging.INFO)
    assert (await FakeTelegram().notifier().send("hello")).ok
    assert TOKEN not in caplog.text


async def test_error_names_status_and_telegram_description():
    step = httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})
    result = await FakeTelegram(step).notifier().send("hello")
    assert result.error == "Telegram returned HTTP 400: Bad Request: chat not found"
    assert result.permanent is True


async def test_failed_alert_is_retried_with_backoff_until_delivered(storage):
    down = [httpx.ConnectError("down"), httpx.Response(500), httpx.ReadTimeout("slow"), httpx.Response(503)]
    tg = FakeTelegram(*down)
    outbox = AlertOutbox(storage, tg.notifier())
    assert outbox.add(1, "flameout", "Possible flameout", ts=1000.0) is True

    delays = [await outbox.deliver_pending(now=1001.0) for _ in range(5)]

    assert delays == [5.0, 15.0, 60.0, 60.0, None]
    assert tg.texts == ["Possible flameout"]
    assert _delivery(storage) == {"flameout": "sent"}
    # Delivered once: neither a new pass nor the same alert raised again sends it a second time.
    assert outbox.add(1, "flameout", "Possible flameout", ts=1100.0) is False
    assert await outbox.deliver_pending(now=1101.0) is None
    assert len(tg.texts) == 1


async def test_rate_limit_uses_the_wait_telegram_asks_for(storage):
    limited = httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 33}})
    outbox = AlertOutbox(storage, FakeTelegram(limited).notifier())
    outbox.add(1, "preheat", "Preheated", ts=1000.0)
    assert await outbox.deliver_pending(now=1001.0) == 33.0


async def test_refused_alert_is_dropped_and_does_not_block_the_next(storage):
    tg = FakeTelegram(httpx.Response(400))
    outbox = AlertOutbox(storage, tg.notifier())
    outbox.add(1, "preheat", "Preheated", ts=1000.0)
    outbox.add(1, "flameout", "Possible flameout", ts=1001.0)
    assert await outbox.deliver_pending(now=1002.0) is None
    assert tg.texts == ["Possible flameout"]
    assert _delivery(storage) == {"preheat": "failed", "flameout": "sent"}


async def test_undelivered_alert_survives_a_restart_and_says_it_is_late(tmp_path):
    db = str(tmp_path / "grill.db")
    first = Storage(db)
    outbox = AlertOutbox(first, FakeTelegram(httpx.ConnectError("down")).notifier())
    outbox.add(1, "flameout", "Possible flameout", ts=1000.0)
    await outbox.deliver_pending(now=1001.0)
    first.close()

    second = Storage(db)
    try:
        tg = FakeTelegram()
        assert await AlertOutbox(second, tg.notifier()).deliver_pending(now=1000.0 + 600) is None
        assert tg.texts == ["Possible flameout (Delayed: this was 10m 00s ago.)"]
    finally:
        second.close()


async def test_alert_expires_instead_of_arriving_days_late(storage):
    tg = FakeTelegram()
    outbox = AlertOutbox(storage, tg.notifier())
    outbox.add(1, "preheat", "Preheated", ts=1000.0)
    assert await outbox.deliver_pending(now=1000.0 + MAX_ALERT_AGE_SECONDS + 1) is None
    assert tg.texts == []
    assert _delivery(storage) == {"preheat": "expired"}


async def test_alerts_are_recorded_but_not_queued_without_telegram(storage):
    outbox = AlertOutbox(storage, TelegramNotifier())
    outbox.add(1, "preheat", "Preheated", ts=1000.0)
    assert storage.pending_alerts() == []
    assert _delivery(storage) == {"preheat": "skipped"}


async def test_background_worker_retries_and_picks_up_new_alerts(storage, monkeypatch):
    monkeypatch.setattr(notify, "RETRY_DELAYS_SECONDS", (0.01,))
    tg = FakeTelegram(httpx.ConnectError("down"), httpx.Response(500))
    outbox = AlertOutbox(storage, tg.notifier())
    outbox.start()
    try:
        now = notify.time.time()
        outbox.add(1, "flameout", "first", ts=now)
        await asyncio.sleep(0.2)
        outbox.add(1, "preheat", "second", ts=now)
        await asyncio.sleep(0.1)
        assert tg.texts == ["first", "second"]
    finally:
        await outbox.stop()
