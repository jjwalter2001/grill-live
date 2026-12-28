"""The alert settings: their defaults, their allowed values and how bad ones are handled."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class AlertConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    errors: bool = True
    preheat: bool = True
    notReached: bool = True
    notReachedMinutes: float = Field(default=30, ge=5, le=240, allow_inf_nan=False)
    probeTarget: bool = True
    lowHopper: bool = True
    lowHopperLbs: float = Field(default=2.0, ge=0, le=100, allow_inf_nan=False)
    flameout: bool = True
    flameoutDrop: float = Field(default=25, ge=5, le=200, allow_inf_nan=False)
    flameoutMinutes: float = Field(default=5, ge=1, le=120, allow_inf_nan=False)
    flameoutWarmupMinutes: float = Field(default=30, ge=0, le=240, allow_inf_nan=False)
    cookDone: bool = True
    lostContact: bool = True
    lostContactMinutes: float = Field(default=5, ge=1, le=120, allow_inf_nan=False)


DEFAULT_ALERT_CONFIG: dict[str, Any] = AlertConfig().model_dump()


def update_alert_config(current: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Apply a change. Raises ValueError naming the first unknown setting or bad value."""
    try:
        return AlertConfig.model_validate({**current, **patch}).model_dump()
    except ValidationError as exc:
        first = exc.errors()[0]
        raise ValueError(f"alertConfig.{'.'.join(map(str, first['loc']))}: {first['msg']}") from exc


def repair_alert_config(stored: Any) -> dict[str, Any]:
    """Read stored settings. An unknown setting or bad value falls back to its default, so it cannot stop the alerts."""
    values = dict(stored) if isinstance(stored, dict) else {}
    try:
        return AlertConfig.model_validate(values).model_dump()
    except ValidationError as exc:
        bad = {err["loc"][0] for err in exc.errors()}
        return AlertConfig.model_validate({k: v for k, v in values.items() if k not in bad}).model_dump()
