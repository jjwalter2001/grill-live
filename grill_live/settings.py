"""User settings: loaded from SQLite at startup and written back on every change."""

from __future__ import annotations

import time
from typing import Any

from grill_live.alert_config import DEFAULT_ALERT_CONFIG, update_alert_config
from grill_live.storage import Storage

PROBE_KEYS = ("p1", "p2", "p3", "p4")


class SettingsStore:
    def __init__(self, storage: Storage) -> None:
        self._storage = storage
        self.values: dict[str, Any] = storage.get_settings()

    def save(self, key: str, value: Any) -> None:
        self.values[key] = value
        self._storage.set_setting(key, value)

    @property
    def lb_per_auger_hour(self) -> float:
        return float(self.values.get("lbPerAugerHour", 4.0))

    @property
    def alert_config(self) -> dict[str, Any]:
        return self.values.get("alertConfig") or dict(DEFAULT_ALERT_CONFIG)

    def set_software_target(self, probe_key: str, temp: int | None) -> None:
        targets = dict(self.values.get("softwareTargets") or {})
        targets[probe_key] = int(temp) if temp is not None else None
        self.save("softwareTargets", targets)

    def update(self, patch: dict[str, Any]) -> None:
        """Apply a partial update from the API. Raises ValueError on an out-of-range value."""
        if patch.get("hopperLbs") is not None:
            lbs = float(patch["hopperLbs"])
            auger_total = float(self.values.get("augerTotal", 0.0))
            hopper = {"lbs": lbs, "at": time.time(), "augerAtFill": auger_total} if lbs > 0 else None
            self.save("hopper", hopper)
        if patch.get("lbPerAugerHour") is not None:
            lph = float(patch["lbPerAugerHour"])
            if not (0.5 <= lph <= 40.0):
                raise ValueError("lbPerAugerHour must be between 0.5 and 40.0")
            self.save("lbPerAugerHour", lph)
        if isinstance(patch.get("apNames"), dict):
            self.save("apNames", {str(k).lower(): str(v)[:80] for k, v in patch["apNames"].items()})
        if isinstance(patch.get("softwareTargets"), dict):
            for key, temp in patch["softwareTargets"].items():
                if key in PROBE_KEYS:
                    self.set_software_target(key, temp)
        if isinstance(patch.get("alertConfig"), dict):
            self.save("alertConfig", update_alert_config(self.alert_config, patch["alertConfig"]))
