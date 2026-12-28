"""Detects a grill that stops answering during a cook, and its return."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from grill_live.alert_config import DEFAULT_ALERT_CONFIG
from grill_live.alerts import fmt_dur


@dataclass(frozen=True)
class ContactAlert:
    cook_id: int
    key: str
    message: str
    ts: float


@dataclass(frozen=True)
class _Watched:
    """The last good reading while a cook was open."""

    cook_id: int
    at: float
    sample: dict[str, Any]

    @property
    def lost_key(self) -> str:
        # The reading's time makes the key unique, so a second loss in the same cook is reported too.
        return f"lost_contact:{int(self.at)}"

    @property
    def restored_key(self) -> str:
        return f"contact_restored:{int(self.at)}"


def _temp(sample: dict[str, Any]) -> str:
    unit = "°F" if sample.get("fahrenheit", True) else "°C"
    return f"{sample['grill']}{unit}" if sample.get("grill") is not None else "an unknown temperature"


class ContactMonitor:
    def __init__(self) -> None:
        self._watched: _Watched | None = None
        self._reported: _Watched | None = None
        self._watching_since: float | None = None

    def resume(self, cook_id: int, sample: dict[str, Any], sent_keys: set[str]) -> None:
        """Continue from the last stored reading of a cook that was open when the app stopped."""
        self._watched = _Watched(cook_id, sample["t"], sample)
        if self._watched.lost_key in sent_keys and self._watched.restored_key not in sent_keys:
            self._reported = self._watched

    def on_reading(self, sample: dict[str, Any], cook_id: int | None, now: float) -> ContactAlert | None:
        """Note a good reading. Returns the recovery message if the loss had been reported."""
        lost, self._reported = self._reported, None
        self._watched = _Watched(cook_id, sample["t"], sample) if cook_id is not None else None
        if lost is None:
            return None
        power = "on" if sample.get("on") else "off"
        return ContactAlert(
            lost.cook_id,
            lost.restored_key,
            f"Contact with the grill restored after {fmt_dur(now - lost.at)}. It is {power}, at {_temp(sample)}.",
            now,
        )

    def check(self, alert_cfg: dict[str, Any] | None, now: float, stale_after: float) -> ContactAlert | None:
        """Return the lost contact message once per loss, or None.

        Time only counts while the app has been running, so a restart does not raise
        an alert on its first failed poll. An open cook whose last reading was already
        older than ``stale_after`` at startup is over, and is not watched.
        """
        if self._watching_since is None:
            self._watching_since = now
            if self._watched is not None and now - self._watched.at > stale_after:
                self._watched = None
        if self._watched is None or self._reported is not None:
            return None
        cfg = {**DEFAULT_ALERT_CONFIG, **(alert_cfg or {})}
        if not cfg["enabled"] or not cfg["lostContact"]:
            return None
        if now - max(self._watched.at, self._watching_since) < float(cfg["lostContactMinutes"]) * 60:
            return None
        self._reported = self._watched
        return ContactAlert(
            self._watched.cook_id,
            self._watched.lost_key,
            f"Lost contact with the grill during a cook: no reading for {fmt_dur(now - self._watched.at)}, "
            f"last seen at {_temp(self._watched.sample)}. Check its power and Wi-Fi.",
            now,
        )
