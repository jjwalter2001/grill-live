"""Simulated PB850PS2 (PBL) grill client for --demo mode and API tests."""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any

from grill_live.grill.base import Capabilities

PB850PS2_INCREMENTS = [
    180, 190, 200, 210, 220, 230, 240, 250, 260, 270,
    280, 290, 300, 325, 350, 375, 400, 450, 500,
]


class SimGrillClient:
    def __init__(self, start_time: float | None = None, fast: bool = False) -> None:
        now = time.time()
        self.start_time = start_time if start_time is not None else now - 9000
        self.t = self.start_time
        self.fast = fast
        self.g = 72.0
        self.fire = 0.0
        self.p1 = 41.0
        self.p2 = 44.0
        self.on = True
        self.set_temp = 225
        self.manual_set_temp: int | None = None
        self.p1_target: int | None = 203
        self.p2_target: int | None = 165
        self.auger = False
        self.igniter = False
        self.prime = False
        self.fahrenheit = True
        self.events = {"bump": self.start_time + 5400, "lid": self.start_time + 7000}
        self.last_raw: dict[str, Any] | None = None

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def capabilities(self, fahrenheit: bool = True) -> Capabilities:
        increments = (
            list(PB850PS2_INCREMENTS)
            if fahrenheit
            else [round((x - 32) * 5 / 9) for x in PB850PS2_INCREMENTS]
        )
        return Capabilities(
            model="PB850PS2",
            board="PBL",
            meat_probes=2,
            native_probe_targets=[1],
            has_lights=False,
            has_prime=True,
            has_power_off=True,
            has_remote_power_on=False,
            min_temp=min(increments),
            max_temp=max(increments),
            temp_increments=increments,
        )

    def _effective_setpoint(self, t: float) -> int:
        if self.manual_set_temp is not None:
            return self.manual_set_temp
        return 275 if t >= self.events["bump"] else 225

    @staticmethod
    def _shown(g: float, set_temp: int) -> int:
        gi = int(round(g))
        return set_temp if set_temp - 4 <= gi <= set_temp + 12 else max(0, gi)

    def _step_to(self, target_t: float) -> None:
        while self.t < target_t:
            dt = min(2.0, target_t - self.t)
            self.t += dt
            if not self.on:
                self.auger = False
                self.igniter = False
                self.fire = max(0.0, self.fire - dt / 120.0)
                self.g = max(70.0, self.g - (self.g - 70.0) * dt / 600.0)
                continue
            sp = self._effective_setpoint(self.t)
            self.set_temp = sp
            age = self.t - self.start_time
            duty = max(0.08, min(1.0, 0.17 + sp / 1000.0 + 0.03 * (sp - self.g)))
            self.auger = (self.t % 20) < duty * 20 if age > 60 else False
            self.igniter = 30 < age < 300
            self.fire += ((1.0 if self.auger else 0.0) + (0.6 if self.igniter else 0.0) - self.fire) * dt / 90.0
            self.g += (0.62 * self.fire - (self.g - 72.0) / 600.0) * dt
            if abs(self.t - self.events["lid"]) < 25:
                self.g -= 0.8 * dt
            k1 = 1.3e-4 * (0.3 if 150 < self.p1 < 168 else 1.0)
            k2 = 1.6e-4 * (0.35 if 145 < self.p2 < 160 else 1.0)
            if age > 1200:
                self.p1 += (self.g - self.p1) * k1 * dt
                self.p2 += (self.g - self.p2) * k2 * dt

    def _snapshot(self, jitter: bool = False) -> dict[str, Any]:
        g_val = self.g + (random.uniform(-0.6, 0.6) if jitter else 0.0)
        g = self._shown(g_val, self.set_temp) if self.on else int(round(self.g))
        age = self.t - self.start_time
        row = {
            "t": round(self.t, 1),
            "on": self.on,
            "grill": max(0, g),
            "set": self.set_temp,
            "p1": int(self.p1) if age > 1200 else None,
            "p2": int(self.p2) if age > 1800 else None,
            "p3": None,
            "p4": None,
            "smoker": max(0, g),
            "p1Target": self.p1_target,
            "p2Target": None,
            "fan": self.on,
            "auger": self.auger or self.prime,
            "igniter": self.igniter,
            "light": False,
            "prime": self.prime,
            "fahrenheit": self.fahrenheit,
            "errors": [],
        }
        return row

    def generate_initial_history(self, step: float = 2.0) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        end = time.time() - 2
        t = self.start_time
        while t < end:
            self._step_to(t)
            rows.append(self._snapshot(jitter=False))
            t += step
        return rows

    async def get_state(self) -> dict[str, Any] | None:
        if not self.fast:
            await asyncio.sleep(random.uniform(0.25, 0.5))
        self._step_to(time.time())
        snap = self._snapshot(jitter=True)
        self.last_raw = dict(snap)
        return {k: v for k, v in snap.items() if k != "t"}

    async def get_info(self) -> dict[str, Any]:
        return {
            "id": "PBL-DEMO",
            "model": "PB850PS2",
            "board": "PBL",
            "reportedApp": "Lowes",
            "fw_id": "20200719-061935",
            "mg_version": "2.17.0",
            "uptime": int(time.time() - self.start_time),
            "ram_free": 57000 + random.randint(-900, 900),
            "ram_min_free": 37624,
            "ram_size": 232236,
            "arch": "esp32",
            "ssid": "Gallifrey II",
            "known": True,
            "tested": True,
            "pbFirmware": "0.5.7",
        }

    async def get_probe_targets(self) -> dict[int, int]:
        out: dict[int, int] = {}
        if self.p1_target is not None:
            out[1] = self.p1_target
        if self.p2_target is not None:
            out[2] = self.p2_target
        return out

    async def start_wifi_scan(self) -> None:
        return None

    async def get_wifi_scan_status(self) -> dict[str, Any]:
        return {
            "scanning": False,
            "results": [
                {"ssid": "Gallifrey II", "bssid": "02:00:00:00:00:01", "rssi": -56 + random.randint(-2, 2), "channel": 1},
                {"ssid": "Neighbor", "bssid": "02:00:00:00:00:02", "rssi": -81, "channel": 11},
            ],
        }

    async def set_grill_temperature(self, temp: int) -> int:
        caps = self.capabilities(fahrenheit=self.fahrenheit)
        if temp not in caps.temp_increments:
            raise ValueError(
                f"Invalid temperature {temp}; accepted setpoints for {caps.model}: {caps.temp_increments}"
            )
        if not self.on:
            raise ValueError("Cannot change grill temperature while the grill is off")
        self.manual_set_temp = temp
        self.set_temp = temp
        return temp

    async def set_probe_target(self, probe: int, temp: int) -> None:
        if probe not in (1, 2):
            raise ValueError(f"Invalid probe {probe}; PB850PS2 supports 2 probes")
        if temp < 50 or temp > 250:
            raise ValueError("Probe target must be between 50 and 250 degrees F")
        if probe == 1:
            self.p1_target = temp
        else:
            self.p2_target = temp

    async def turn_grill_off(self) -> None:
        self.on = False
        self.auger = False
        self.igniter = False
        self.prime = False

    async def set_light(self, on: bool) -> None:
        raise ValueError("PB850PS2 does not have a controllable light")

    async def set_primer_motor(self, on: bool) -> None:
        self.prime = bool(on)
