"""pytboss-backed local HTTP grill client."""

from __future__ import annotations

import logging
from typing import Any

from pytboss import HttpConnection, PitBoss
from pytboss.exceptions import NotConnectedError

from grill_live.grill.base import Capabilities

logger = logging.getLogger(__name__)

_ERROR_MAP: tuple[tuple[str, str], ...] = (
    ("err1", "Probe 1 error"),
    ("err2", "Probe 2 error"),
    ("err3", "Probe 3 error"),
    ("highTempErr", "Over temperature"),
    ("fanErr", "Fan error"),
    ("hotErr", "Igniter error"),
    ("motorErr", "Auger error"),
    ("noPellets", "Out of pellets"),
    ("erL", "Start-up failed (ErL)"),
)

NO_PROBE = 960


def _sanitize_probe(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    if iv <= 0 or iv >= NO_PROBE:
        return None
    return iv


def _sanitize_temp(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    return iv if iv >= 0 else None


_TEMP_KEYS = ("grillTemp", "grillSetTemp", "smokerActTemp", "isFahrenheit", "p1Temp", "p1Target")


def normalize_pytboss_state(raw: dict[str, Any], meat_probes: int) -> dict[str, Any] | None:
    """Convert a pytboss StateDict into grill-live's canonical reading dict.

    Handles partial frames (e.g. sc_12 temperature frame arriving before sc_11
    status frame after an MCU command) by only populating keys whose source
    frame is present in ``raw``.
    """
    if not raw:
        return None
    out: dict[str, Any] = {}
    if any(k in raw for k in _TEMP_KEYS):
        out["grill"] = _sanitize_temp(raw.get("grillTemp"))
        out["set"] = _sanitize_temp(raw.get("grillSetTemp"))
        out["smoker"] = _sanitize_temp(raw.get("smokerActTemp"))
        out["p1"] = _sanitize_probe(raw.get("p1Temp")) if meat_probes >= 1 else None
        out["p2"] = _sanitize_probe(raw.get("p2Temp")) if meat_probes >= 2 else None
        out["p3"] = _sanitize_probe(raw.get("p3Temp")) if meat_probes >= 3 else None
        out["p4"] = _sanitize_probe(raw.get("p4Temp")) if meat_probes >= 4 else None
        out["p1Target"] = _sanitize_probe(raw.get("p1Target")) if meat_probes >= 1 else None
        out["p2Target"] = _sanitize_probe(raw.get("p2Target")) if meat_probes >= 2 else None
        if "isFahrenheit" in raw:
            out["fahrenheit"] = bool(raw.get("isFahrenheit"))
    if "moduleIsOn" in raw:
        out["on"] = bool(raw.get("moduleIsOn"))
        out["fan"] = bool(raw.get("fanState"))
        out["auger"] = bool(raw.get("motorState"))
        out["igniter"] = bool(raw.get("hotState"))
        out["light"] = bool(raw.get("lightState"))
        out["prime"] = bool(raw.get("primeState"))
        out["errors"] = [label for key, label in _ERROR_MAP if bool(raw.get(key))]
    return out or None


class PytbossGrillClient:
    def __init__(
        self,
        host: str,
        model: str = "PB850PS2",
        control_board: str | None = None,
        timeout: float = 8.0,
        conn: Any | None = None,
    ) -> None:
        self.host = host
        self.model = model
        self.control_board = control_board
        self._conn = conn if conn is not None else HttpConnection(host, timeout=timeout)
        self._boss = PitBoss(self._conn, grill_model=model, control_board=control_board)
        self.last_raw: dict[str, Any] | None = None
        self._last_fahrenheit = True
        self._connected = False

    async def start(self) -> None:
        """Load the grill's specification and connect. An unreachable grill is not an error: later requests try again."""
        try:
            await self._boss.start()
            self._connected = True
        except NotConnectedError as exc:
            logger.warning("Grill not reachable at startup, will keep trying: %s", exc)

    async def _connect(self) -> None:
        if not self._connected:
            await self._conn.connect()
            self._connected = True

    async def stop(self) -> None:
        await self._boss.stop()

    def capabilities(self, fahrenheit: bool = True) -> Capabilities:
        spec = self._boss.spec
        cmds = spec.control_board.commands
        meat_probes = int(spec.meat_probes or 0)
        native_targets = [
            n for n in range(1, meat_probes + 1) if self._boss.probe_target_command(n) is not None
        ]
        accepted = list(self._boss.accepted_setpoints(fahrenheit) or [])
        if not accepted and fahrenheit:
            accepted = list(spec.temp_increments or [])
        elif not accepted and not fahrenheit:
            accepted = list(spec.celsius_temp_increments or [])
        return Capabilities(
            model=spec.name,
            board=spec.control_board.name,
            meat_probes=meat_probes,
            native_probe_targets=native_targets,
            has_lights=bool(spec.has_lights) and "turn-light-on" in cmds and "turn-light-off" in cmds,
            has_prime="turn-primer-motor-on" in cmds and "turn-primer-motor-off" in cmds,
            has_power_off="turn-off" in cmds,
            has_remote_power_on=False,
            min_temp=int(spec.min_temp) if spec.min_temp is not None else (min(accepted) if accepted else 180),
            max_temp=int(spec.max_temp) if spec.max_temp is not None else (max(accepted) if accepted else 500),
            temp_increments=accepted,
        )

    async def get_state(self) -> dict[str, Any] | None:
        await self._connect()
        raw = await self._boss.get_state()
        if not raw:
            # Firmware blanks sc_11/sc_12 briefly after an MCU command; keep prior sample.
            return None
        self.last_raw = dict(raw)
        caps = self.capabilities(fahrenheit=bool(raw.get("isFahrenheit", self._last_fahrenheit)))
        norm = normalize_pytboss_state(self.last_raw, meat_probes=caps.meat_probes)
        if norm is not None and "fahrenheit" in norm:
            self._last_fahrenheit = norm["fahrenheit"]
        return norm

    async def get_info(self) -> dict[str, Any]:
        await self._connect()
        info = await self._conn.send_command("Sys.GetInfo", {})
        info_dict = dict(info) if isinstance(info, dict) else {}
        pb_fw: str | None = None
        try:
            raw_fw = await self._boss.get_firmware_version()
            if isinstance(raw_fw, dict):
                val = raw_fw.get("firmwareVersion")
                pb_fw = str(val) if val is not None else None
            elif raw_fw is not None:
                pb_fw = str(raw_fw)
        except Exception as exc:
            logger.debug("PB.GetFirmwareVersion failed: %s", exc)
        spec = self._boss.spec
        return {
            "fw_id": info_dict.get("fw_id"),
            "mg_version": info_dict.get("mg_version"),
            "uptime": info_dict.get("uptime"),
            "ram_free": info_dict.get("ram_free"),
            "ram_min_free": info_dict.get("ram_min_free"),
            "ram_size": info_dict.get("ram_size"),
            "arch": info_dict.get("arch"),
            "id": info_dict.get("id"),
            "ssid": (info_dict.get("wifi") or {}).get("ssid"),
            "board": spec.control_board.name,
            "model": spec.name,
            "reportedApp": info_dict.get("app"),
            "known": True,
            "tested": True,
            "pbFirmware": pb_fw,
        }

    async def get_probe_targets(self) -> dict[int, int]:
        try:
            targets = await self._boss.get_probe_targets()
            return {int(k): int(v) for k, v in (targets or {}).items() if v is not None}
        except Exception as exc:
            logger.debug("get_probe_targets failed: %s", exc)
            return {}

    async def start_wifi_scan(self) -> None:
        await self._boss.start_wifi_scan()

    async def get_wifi_scan_status(self) -> dict[str, Any]:
        res = await self._boss.get_wifi_scan_status()
        return dict(res) if isinstance(res, dict) else {}

    async def set_grill_temperature(self, temp: int) -> int:
        caps = self.capabilities(fahrenheit=self._last_fahrenheit)
        if caps.temp_increments and temp not in caps.temp_increments:
            raise ValueError(
                f"Invalid temperature {temp}; accepted setpoints for {caps.model}: {caps.temp_increments}"
            )
        await self._boss.set_grill_temperature(temp)
        return temp

    async def set_probe_target(self, probe: int, temp: int) -> None:
        caps = self.capabilities(fahrenheit=self._last_fahrenheit)
        if probe < 1 or probe > caps.meat_probes:
            raise ValueError(f"Invalid probe {probe}; {caps.model} supports {caps.meat_probes} probes")
        lo, hi = (50, 250) if self._last_fahrenheit else (10, 125)
        if temp < lo or temp > hi:
            unit = "F" if self._last_fahrenheit else "C"
            raise ValueError(f"Probe target must be between {lo} and {hi} degrees {unit}")
        await self._boss.set_probe_target(probe, temp)

    async def turn_grill_off(self) -> None:
        caps = self.capabilities(fahrenheit=self._last_fahrenheit)
        if not caps.has_power_off:
            raise ValueError(f"{caps.model} does not expose a power-off command")
        await self._boss.turn_grill_off()

    async def set_light(self, on: bool) -> None:
        caps = self.capabilities(fahrenheit=self._last_fahrenheit)
        if not caps.has_lights:
            raise ValueError(f"{caps.model} does not have a controllable light")
        if on:
            await self._boss.turn_light_on()
        else:
            await self._boss.turn_light_off()

    async def set_primer_motor(self, on: bool) -> None:
        caps = self.capabilities(fahrenheit=self._last_fahrenheit)
        if not caps.has_prime:
            raise ValueError(f"{caps.model} does not support prime motor control")
        if on:
            await self._boss.turn_primer_motor_on()
        else:
            await self._boss.turn_primer_motor_off()
