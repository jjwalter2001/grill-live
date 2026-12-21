"""Single-writer async grill poller with serialized RPC lock and alert dispatch."""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from typing import Any

from grill_live.alerts import DEFAULT_ALERT_CONFIG, TelegramNotifier, evaluate_alerts
from grill_live.analytics import compute_derived
from grill_live.config import AppConfig
from grill_live.grill.base import GrillClient
from grill_live.storage import Storage

logger = logging.getLogger(__name__)


class GrillPoller:
    def __init__(
        self,
        config: AppConfig,
        client: GrillClient,
        storage: Storage,
        notifier: TelegramNotifier | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.storage = storage
        self.notifier = notifier or TelegramNotifier()
        self._rpc_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

        self.samples: list[dict[str, Any]] = storage.get_recent_readings(30000)
        self.settings: dict[str, Any] = storage.get_settings()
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

    def idle_threshold(self, fahrenheit: bool | None = None) -> float:
        is_f = bool(self.latest.get("fahrenheit", True)) if fahrenheit is None else fahrenheit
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
        if not (self.latest.get("sample") or {}).get("on") and self._consecutive_fail >= 3:
            return self.config.idle_interval
        return self.config.interval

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
            try:
                await self.poll_once(now=started)
                self._consecutive_fail = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._consecutive_fail += 1
                self.link["fail"] += 1
                self.latest["error"] = f"{type(exc).__name__}: {exc}"
                logger.warning("Poll error: %s", self.latest["error"])
            elapsed = time.time() - started
            wait = max(0.2, self.current_interval() - elapsed)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait)
            except TimeoutError:
                pass

    async def poll_once(self, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        # The ESP32 stalls briefly during Wi-Fi scans; skip polling meanwhile.
        if self._scan["pending"] and now - self._scan["last"] < 6:
            return

        async with self._rpc_lock:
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

            cur = self.latest.get("sample")
            if cur and cur.get("on") and (now - self._last_targets > 10):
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
            self.settings["augerTotal"] = float(self.settings.get("augerTotal", 0.0)) + (row["t"] - prev["t"])
            if now - self._last_auger_save > 60:
                self.storage.set_setting("augerTotal", self.settings["augerTotal"])
                self._last_auger_save = now

        cooling = self.is_cooling(row)
        should_record = bool(row.get("on")) or cooling or self.storage.active_cook_id is not None
        cook_id: int | None = None
        if should_record:
            info = self.latest.get("info") or {}
            cook_id = self.storage.record_reading(
                row,
                model=info.get("model") or self.config.model,
                board=info.get("board") or self.config.board,
                lb_per_auger_hour=float(self.settings.get("lbPerAugerHour", 4.0)),
                cooling=cooling,
            )
            row["cookId"] = cook_id
            self.samples.append(row)
            if len(self.samples) > 30000:
                del self.samples[:5000]
        else:
            row["cookId"] = None

        self.latest.update(
            sample=row,
            error=None,
            lastOk=now,
            fahrenheit=bool(row.get("fahrenheit", True)),
        )
        self._prev_sample = row

        # Evaluate and persist/send alerts
        derived = self.current_derived(now=now)
        sent_keys = self.storage.get_sent_alert_keys(cook_id)
        emitted, self._flameout_since = evaluate_alerts(
            sample=row,
            prev_sample=prev,
            derived=derived,
            cook_id=cook_id,
            alert_cfg=self.settings.get("alertConfig", DEFAULT_ALERT_CONFIG),
            already_sent=sent_keys,
            now=now,
            fahrenheit=bool(row.get("fahrenheit", True)),
            flameout_since=self._flameout_since,
            software_targets=self.effective_software_targets(),
        )
        for key, msg in emitted:
            if self.storage.record_alert(cook_id, key, msg, ts=now):
                if self.notifier.configured:
                    asyncio.create_task(self.notifier.send(msg))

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
            ap_names = self.settings.get("apNames") or {}
            self.wifi.update(
                rssi=best.get("rssi"),
                bssid=bssid,
                channel=best.get("channel"),
                name=ap_names.get(bssid.lower()),
            )

    def effective_software_targets(self) -> dict[str, int | None]:
        out: dict[str, int | None] = {}
        stored = self.settings.get("softwareTargets") or {}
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
            settings=self.settings,
            link_stats=self.link,
            wifi_info=self.wifi,
            now=now,
            fahrenheit=bool(self.latest.get("fahrenheit", True)),
            software_targets=self.effective_software_targets(),
        )

    def build_state_payload(self, actor: str = "local") -> dict[str, Any]:
        now = time.time()
        caps = self.client.capabilities(fahrenheit=bool(self.latest.get("fahrenheit", True))).to_dict()
        return {
            "sample": self.latest.get("sample"),
            "info": self.latest.get("info"),
            "capabilities": caps,
            "error": self.latest.get("error"),
            "fahrenheit": bool(self.latest.get("fahrenheit", True)),
            "lastOk": self.latest.get("lastOk", 0.0),
            "now": now,
            "demo": self.config.demo,
            "phoneUrl": self.config.phone_url,
            "activeCookId": self.storage.active_cook_id,
            "idle": self.is_idle(),
            "cooling": self.is_cooling(),
            "pollInterval": self.current_interval(),
            "derived": self.current_derived(now=now),
            "series": {
                "rtt": [round(x) for x in self.link["rtt"]],
                "ram": list(self.ram_hist),
            },
            "alerts": {
                "config": self.settings.get("alertConfig", dict(DEFAULT_ALERT_CONFIG)),
                "telegramConfigured": self.notifier.configured,
            },
            "softwareTargets": self.effective_software_targets(),
            "auth": {
                "enabled": self.config.auth_enabled,
                "actor": actor,
            },
        }

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "hopperLbs" in patch and patch["hopperLbs"] is not None:
            lbs = float(patch["hopperLbs"])
            if lbs <= 0:
                self.settings["hopper"] = None
            else:
                self.settings["hopper"] = {
                    "lbs": lbs,
                    "at": time.time(),
                    "augerAtFill": float(self.settings.get("augerTotal", 0.0)),
                }
            self.storage.set_setting("hopper", self.settings["hopper"])
        if "lbPerAugerHour" in patch and patch["lbPerAugerHour"] is not None:
            lph = float(patch["lbPerAugerHour"])
            if not (0.5 <= lph <= 40.0):
                raise ValueError("lbPerAugerHour must be between 0.5 and 40.0")
            self.settings["lbPerAugerHour"] = lph
            self.storage.set_setting("lbPerAugerHour", lph)
        if "apNames" in patch and isinstance(patch["apNames"], dict):
            cleaned = {str(k).lower(): str(v)[:80] for k, v in patch["apNames"].items()}
            self.settings["apNames"] = cleaned
            self.storage.set_setting("apNames", cleaned)
        if "softwareTargets" in patch and isinstance(patch["softwareTargets"], dict):
            sw = dict(self.settings.get("softwareTargets") or {})
            for k, v in patch["softwareTargets"].items():
                if k in ("p1", "p2", "p3", "p4"):
                    sw[k] = int(v) if v is not None else None
            self.settings["softwareTargets"] = sw
            self.storage.set_setting("softwareTargets", sw)
        if "alertConfig" in patch and isinstance(patch["alertConfig"], dict):
            merged = dict(DEFAULT_ALERT_CONFIG)
            merged.update(self.settings.get("alertConfig") or {})
            merged.update(patch["alertConfig"])
            self.settings["alertConfig"] = merged
            self.storage.set_setting("alertConfig", merged)
        return self.settings

    async def set_grill_temp(self, temp: int, actor: str) -> int:
        cur = self.latest.get("sample") or {}
        if not cur.get("on"):
            self.storage.log_command(actor, "set_grill_temp", {"temp": temp}, False, "grill is off")
            raise ValueError("Cannot change grill temperature while the grill is off")
        async with self._rpc_lock:
            try:
                applied = await self.client.set_grill_temperature(temp)
                self.storage.log_command(actor, "set_grill_temp", {"temp": applied}, True)
                self._last_targets = 0.0
                return applied
            except Exception as exc:
                self.storage.log_command(actor, "set_grill_temp", {"temp": temp}, False, str(exc))
                raise

    async def set_probe_target(self, probe: int, temp: int | None, actor: str) -> dict[str, Any]:
        caps = self.client.capabilities(fahrenheit=bool(self.latest.get("fahrenheit", True)))
        if probe < 1 or probe > caps.meat_probes:
            raise ValueError(f"Invalid probe {probe}; {caps.model} supports {caps.meat_probes} probes")
        key = f"p{probe}"
        sw = dict(self.settings.get("softwareTargets") or {})
        if temp is None:
            sw[key] = None
            self.settings["softwareTargets"] = sw
            self.storage.set_setting("softwareTargets", sw)
            self.probe_targets.pop(probe, None)
            self.storage.log_command(actor, "clear_probe_target", {"probe": probe}, True)
            return {"probe": probe, "temp": None, "native": probe in caps.native_probe_targets}

        cur = self.latest.get("sample") or {}
        native = probe in caps.native_probe_targets
        written_to_grill = False
        if cur.get("on"):
            async with self._rpc_lock:
                try:
                    await self.client.set_probe_target(probe, temp)
                    written_to_grill = True
                    self.probe_targets[probe] = temp
                    self.storage.log_command(
                        actor,
                        "set_probe_target",
                        {"probe": probe, "temp": temp, "native": native},
                        True,
                    )
                except Exception as exc:
                    self.storage.log_command(
                        actor,
                        "set_probe_target",
                        {"probe": probe, "temp": temp, "native": native},
                        False,
                        str(exc),
                    )
                    raise
        else:
            # Store app-side target even while off so alerts trigger once cooking starts.
            self.storage.log_command(
                actor,
                "set_probe_target_local",
                {"probe": probe, "temp": temp, "native": False},
                True,
            )

        sw[key] = int(temp)
        self.settings["softwareTargets"] = sw
        self.storage.set_setting("softwareTargets", sw)
        return {
            "probe": probe,
            "temp": int(temp),
            "native": native,
            "writtenToGrill": written_to_grill,
        }

    async def power_off(self, actor: str) -> None:
        async with self._rpc_lock:
            try:
                await self.client.turn_grill_off()
                self.storage.log_command(actor, "power_off", {}, True)
            except Exception as exc:
                self.storage.log_command(actor, "power_off", {}, False, str(exc))
                raise

    async def set_prime(self, on: bool, actor: str) -> None:
        async with self._rpc_lock:
            try:
                await self.client.set_primer_motor(on)
                self.storage.log_command(actor, "set_prime", {"on": on}, True)
            except Exception as exc:
                self.storage.log_command(actor, "set_prime", {"on": on}, False, str(exc))
                raise

    async def set_light(self, on: bool, actor: str) -> None:
        async with self._rpc_lock:
            try:
                await self.client.set_light(on)
                self.storage.log_command(actor, "set_light", {"on": on}, True)
            except Exception as exc:
                self.storage.log_command(actor, "set_light", {"on": on}, False, str(exc))
                raise
