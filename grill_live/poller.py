"""Single-writer async grill poller with serialized RPC lock and alert dispatch."""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from typing import Any

from grill_live.alerts import evaluate_alerts
from grill_live.analytics import RECENT_SECONDS, compute_derived
from grill_live.config import AppConfig
from grill_live.contact import ContactAlert, ContactMonitor
from grill_live.cooks import COOK_RESUME_GAP_SECONDS, CookClosed, CookTracker
from grill_live.grill.base import GrillClient
from grill_live.notify import AlertOutbox, TelegramNotifier
from grill_live.settings import SettingsStore
from grill_live.storage import Storage

logger = logging.getLogger(__name__)


class GrillPoller:
    def __init__(
        self,
        config: AppConfig,
        client: GrillClient,
        storage: Storage,
        outbox: AlertOutbox | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.storage = storage
        self.outbox = outbox or AlertOutbox(storage, TelegramNotifier())
        self.rpc_lock = asyncio.Lock()  # held for every request to the grill
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

        self.settings = SettingsStore(storage)
        self.tracker = CookTracker(storage)
        # Recent readings only. Figures for the whole cook come from the tracker.
        self.samples = collections.deque(storage.get_recent_readings(RECENT_SECONDS))
        self.latest: dict[str, Any] = {
            "sample": self.samples[-1] if self.samples else None,
            "info": None,
            "error": None,
            "fahrenheit": (self.samples[-1].get("fahrenheit", True) if self.samples else True),
            "lastOk": 0.0,
        }
        self.probe_targets: dict[int, int] = {}
        self.link: dict[str, Any] = {"ok": 0, "fail": 0, "rtt": collections.deque(maxlen=150)}
        self.ram_hist: collections.deque[list[int]] = collections.deque(maxlen=240)
        self.wifi: dict[str, Any] = {
            "rssi": None,
            "bssid": None,
            "channel": None,
            "name": None,
            "seen": None,
            "at": None,
        }
        self._flameout_since: float | None = None
        self._prev_sample: dict[str, Any] | None = self.samples[-1] if self.samples else None
        self._last_info = 0.0
        self._last_targets = 0.0
        self._last_auger_save = 0.0
        self._consecutive_fail = 0
        self._scan = {"pending": False, "last": 0.0}
        self._last_beat = time.monotonic()
        self._contact = ContactMonitor()
        open_cook = self.tracker.cook_id
        if open_cook is not None and self._prev_sample and self._prev_sample["cookId"] == open_cook:
            self._contact.resume(open_cook, self._prev_sample, storage.get_sent_alert_keys(open_cook))

    @property
    def fahrenheit(self) -> bool:
        return bool(self.latest.get("fahrenheit", True))

    @property
    def grill_is_on(self) -> bool:
        return bool((self.latest.get("sample") or {}).get("on"))

    def refresh_probe_targets_soon(self) -> None:
        """Read the probe targets back from the grill on the next poll."""
        self._last_targets = 0.0

    def idle_threshold(self, fahrenheit: bool | None = None) -> float:
        is_f = self.fahrenheit if fahrenheit is None else fahrenheit
        if is_f:
            return float(self.config.idle_temp_f)
        return round((self.config.idle_temp_f - 32.0) * 5.0 / 9.0, 1)

    def is_cooling(self, sample: dict[str, Any] | None = None) -> bool:
        s = sample if sample is not None else self.latest.get("sample")
        if not s or s.get("on"):
            return False
        if bool(s.get("fan")):
            return True
        g = s.get("grill")
        if g is not None:
            return float(g) >= self.idle_threshold(bool(s.get("fahrenheit", True)))
        return False

    def is_idle(self, sample: dict[str, Any] | None = None) -> bool:
        s = sample if sample is not None else self.latest.get("sample")
        return s is not None and not s.get("on") and not self.is_cooling(s)

    def current_interval(self) -> float:
        if self.is_idle():
            return self.config.idle_interval
        if not self.grill_is_on and self._consecutive_fail >= 3:
            return self.config.idle_interval
        return self.config.interval

    def is_running(self) -> bool:
        """Whether the poll loop is still turning. An unreachable grill does not count against it."""
        if self._task is None or self._task.done():
            return False
        # The longest healthy gap is one wait plus one poll whose requests all time out (about
        # 40 s), possibly queued behind a control command.
        allowed = max(self.config.interval, self.config.idle_interval) + 120
        return time.monotonic() - self._last_beat <= allowed

    def start(self) -> None:
        if self._task is None:
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run(), name="grill-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            started = time.time()
            self._last_beat = time.monotonic()
            await self._tick(started)
            elapsed = time.time() - started
            wait = max(0.2, self.current_interval() - elapsed)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait)
            except TimeoutError:
                pass

    async def _tick(self, now: float) -> None:
        """Poll once and check for lost contact. Never raises, so the loop keeps going."""
        try:
            await self.poll_once(now=now)
            self._consecutive_fail = 0
        except Exception as exc:
            self._consecutive_fail += 1
            self.link["fail"] += 1
            self.latest["error"] = f"{type(exc).__name__}: {exc}"
            logger.warning("Poll error: %s", self.latest["error"])
        try:
            self._raise_contact(
                self._contact.check(self.settings.alert_config, now=now, stale_after=COOK_RESUME_GAP_SECONDS)
            )
        except Exception:
            logger.exception("Lost contact check failed")

    def _raise_contact(self, alert: ContactAlert | None) -> None:
        if alert is not None:
            self.outbox.add(alert.cook_id, alert.key, alert.message, ts=alert.ts)

    async def poll_once(self, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        # The ESP32 stalls briefly during Wi-Fi scans; skip polling meanwhile.
        if self._scan["pending"] and now - self._scan["last"] < 6:
            return

        async with self.rpc_lock:
            info_interval = 300 if self.is_idle() else 30
            if now - self._last_info > info_interval or self.latest["info"] is None:
                info = await self.client.get_info()
                self.latest["info"] = info
                if info.get("ram_free") is not None:
                    self.ram_hist.append([round(now), int(info["ram_free"])])
                self._last_info = now

            t0 = time.perf_counter()
            state = await self.client.get_state()
            rtt = (time.perf_counter() - t0) * 1000.0
            self.link["ok"] += 1
            self.link["rtt"].append(rtt)

            if state is not None:
                self._ingest(state, now)

            if self.grill_is_on and (now - self._last_targets > 10):
                targets = await self.client.get_probe_targets()
                if targets:
                    self.probe_targets = targets
                self._last_targets = now

            if not self.is_idle():
                await self._wifi_step(now)

    def _ingest(self, state: dict[str, Any], now: float) -> None:
        if self._prev_sample is not None:
            row = {k: v for k, v in self._prev_sample.items() if k not in ("t", "cookId")}
            row.update(state)
        else:
            if "on" not in state:
                # Wait for an initial frame with status fields before creating a cook or ingesting.
                return
            row = dict(state)
        row.setdefault("errors", [])
        row.setdefault("fahrenheit", True)
        row["t"] = round(now, 1)
        prev = self._prev_sample
        if prev and prev.get("auger") and 0 < (row["t"] - prev["t"]) < 15:
            auger_total = float(self.settings.values.get("augerTotal", 0.0)) + (row["t"] - prev["t"])
            self.settings.values["augerTotal"] = auger_total
            if now - self._last_auger_save > 60:
                self.settings.save("augerTotal", auger_total)
                self._last_auger_save = now

        info = self.latest.get("info") or {}
        tracked = self.tracker.record(
            row,
            model=info.get("model") or self.config.model,
            board=info.get("board") or self.config.board,
            lb_per_auger_hour=self.settings.lb_per_auger_hour,
            cooling=self.is_cooling(row),
        )
        cook_id = row["cookId"] = tracked.cook_id
        if tracked.recorded:
            self.samples.append(row)
            while self.samples[0]["t"] < row["t"] - RECENT_SECONDS:
                self.samples.popleft()

        self.latest.update(
            sample=row,
            error=None,
            lastOk=now,
            fahrenheit=bool(row.get("fahrenheit", True)),
        )
        self._prev_sample = row

        self._raise_contact(self._contact.on_reading(row, self.tracker.cook_id, now=now))

        # Evaluate and queue alerts
        finished = next((e for e in tracked.events if isinstance(e, CookClosed) and e.reason == "off"), None)
        derived = self.current_derived(now=now)
        sent_keys = self.storage.get_sent_alert_keys(cook_id)
        emitted, self._flameout_since = evaluate_alerts(
            sample=row,
            derived=derived,
            cook_id=cook_id,
            alert_cfg=self.settings.alert_config,
            already_sent=sent_keys,
            now=now,
            fahrenheit=bool(row.get("fahrenheit", True)),
            flameout_since=self._flameout_since,
            software_targets=self.effective_software_targets(),
            finished_cook=self.storage.get_cook(finished.cook_id) if finished else None,
        )
        for key, msg in emitted:
            self.outbox.add(cook_id, key, msg, ts=now)

    async def _wifi_step(self, now: float) -> None:
        if not self.config.wifi_scan_every:
            return
        if not self._scan["pending"]:
            if now - self._scan["last"] >= self.config.wifi_scan_every:
                await self.client.start_wifi_scan()
                self._scan.update(pending=True, last=now)
            return
        res = await self.client.get_wifi_scan_status()
        if res.get("results") is None:
            if now - self._scan["last"] > 30:
                self._scan["pending"] = False
            return
        self._scan["pending"] = False
        ssid = (self.latest.get("info") or {}).get("ssid")
        mine = [r for r in res["results"] if r.get("ssid") == ssid]
        best = max(mine, key=lambda r: r.get("rssi", -999)) if mine else None
        self.wifi.update(seen=len(res["results"]), at=now)
        if best:
            bssid = str(best.get("bssid", ""))
            ap_names = self.settings.values.get("apNames") or {}
            self.wifi.update(
                rssi=best.get("rssi"),
                bssid=bssid,
                channel=best.get("channel"),
                name=ap_names.get(bssid.lower()),
            )

    def effective_software_targets(self) -> dict[str, int | None]:
        out: dict[str, int | None] = {}
        stored = self.settings.values.get("softwareTargets") or {}
        for k, v in stored.items():
            out[k] = int(v) if v is not None else None
        for probe_num, val in self.probe_targets.items():
            key = f"p{probe_num}"
            if out.get(key) is None:
                out[key] = int(val)
        return out

    def current_derived(self, now: float | None = None) -> dict[str, Any]:
        now = now if now is not None else time.time()
        return compute_derived(
            rows=self.samples,
            cook=self.tracker.totals,
            settings=self.settings.values,
            link_stats=self.link,
            wifi_info=self.wifi,
            now=now,
            fahrenheit=self.fahrenheit,
            software_targets=self.effective_software_targets(),
        )

    def build_state_payload(self, actor: str = "local") -> dict[str, Any]:
        now = time.time()
        caps = self.client.capabilities(fahrenheit=self.fahrenheit).to_dict()
        return {
            "sample": self.latest.get("sample"),
            "info": self.latest.get("info"),
            "capabilities": caps,
            "error": self.latest.get("error"),
            "fahrenheit": self.fahrenheit,
            "lastOk": self.latest.get("lastOk", 0.0),
            "now": now,
            "demo": self.config.demo,
            "activeCookId": self.tracker.cook_id,
            "idle": self.is_idle(),
            "cooling": self.is_cooling(),
            "pollInterval": self.current_interval(),
            "derived": self.current_derived(now=now),
            "series": {
                "rtt": [round(x) for x in self.link["rtt"]],
                "ram": list(self.ram_hist),
            },
            "alerts": {
                "config": self.settings.alert_config,
                "telegramConfigured": self.outbox.configured,
            },
            "softwareTargets": self.effective_software_targets(),
            "auth": {
                "enabled": self.config.auth_enabled,
                "actor": actor,
            },
        }
