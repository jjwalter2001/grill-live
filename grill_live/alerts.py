"""Pure alert evaluation and async Telegram notification sender."""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"

DEFAULT_ALERT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "errors": True,
    "preheat": True,
    "probeTarget": True,
    "lowHopper": True,
    "lowHopperLbs": 2.0,
    "flameout": True,
    "flameoutDrop": 25,
    "flameoutMinutes": 5,
    "flameoutWarmupMinutes": 30,
    "cookDone": True,
}


def _fmt_dur(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    s = max(0, int(round(seconds)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {sec:02d}s"
    return f"{sec}s"


def _flameout_reference(set_temp: float, derived: dict[str, Any], warmup_secs: float, now: float) -> float:
    """Temperature the grill should be holding right now.

    While warming up to a raised set point, that is the last set point it actually
    reached, so a fire that dies mid-ramp is still caught.
    """
    held, changed_at = derived.get("heldSet"), derived.get("setChangedAt")
    if held is None or changed_at is None or now - changed_at >= warmup_secs:
        return set_temp
    return min(held, set_temp)


def evaluate_alerts(
    sample: dict[str, Any],
    prev_sample: dict[str, Any] | None,
    derived: dict[str, Any],
    cook_id: int | None,
    alert_cfg: dict[str, Any] | None,
    already_sent: set[str],
    now: float,
    fahrenheit: bool = True,
    flameout_since: float | None = None,
    software_targets: dict[str, int | None] | None = None,
) -> tuple[list[tuple[str, str]], float | None]:
    """Evaluate cook alert conditions. Pure function returning (alerts, flameout_since)."""
    cfg = dict(DEFAULT_ALERT_CONFIG)
    if alert_cfg:
        cfg.update(alert_cfg)
    if not cfg.get("enabled"):
        return [], None

    unit = "°F" if fahrenheit else "°C"
    emitted: list[tuple[str, str]] = []
    sw_targets = software_targets or {}

    def emit(key: str, message: str) -> None:
        if key not in already_sent and not any(k == key for k, _ in emitted):
            emitted.append((key, message))

    # 1. Hardware / firmware errors
    if cfg.get("errors"):
        for err in sample.get("errors") or []:
            emit(f"error:{err}", f"Grill alert: {err}")

    # 2. Preheat reached
    if cfg.get("preheat") and sample.get("on") and derived.get("reachedAt") is not None:
        set_temp = sample.get("set")
        if set_temp is not None:
            emit(
                "preheat",
                f"Grill preheated to {set_temp}{unit} (cook time: {_fmt_dur(derived.get('preheatSeconds'))}).",
            )

    # 3. Probe targets reached (native or software target)
    if cfg.get("probeTarget") and sample.get("on"):
        for idx, (pkey, tkey) in enumerate(
            (("p1", "p1Target"), ("p2", "p2Target"), ("p3", None), ("p4", None)),
            start=1,
        ):
            val = sample.get(pkey)
            if val is None:
                continue
            tgt = sample.get(tkey) if tkey else None
            if tgt is None and sw_targets.get(pkey) is not None:
                tgt = int(sw_targets[pkey])
            if tgt is not None and val >= tgt:
                emit(
                    f"probe:{pkey}:{tgt}",
                    f"Probe {idx} reached target {tgt}{unit} (reading {val}{unit}).",
                )

    # 4. Low hopper
    hopper = derived.get("hopper")
    if cfg.get("lowHopper") and hopper is not None:
        threshold = float(cfg.get("lowHopperLbs", 2.0))
        left = float(hopper["left"])
        if left <= threshold:
            emit(
                "low_hopper",
                f"Low pellet hopper: approximately {left:.1f} lb remaining.",
            )

    # 5. Sustained flameout after preheat, allowing for warm-up to a raised set point
    new_flameout_since: float | None = None
    if cfg.get("flameout") and sample.get("on") and derived.get("reachedAt") is not None:
        g, s = sample.get("grill"), sample.get("set")
        drop = float(cfg.get("flameoutDrop", 25))
        if not fahrenheit:
            drop = drop / 1.8
        hold_secs = float(cfg.get("flameoutMinutes", 5)) * 60.0
        warmup_secs = float(cfg.get("flameoutWarmupMinutes", 30)) * 60.0
        if g is not None and s and g <= _flameout_reference(s, derived, warmup_secs, now) - drop:
            new_flameout_since = flameout_since if flameout_since is not None else now
            if now - new_flameout_since >= hold_secs:
                emit(
                    "flameout",
                    f"Possible flameout: grill at {g}{unit}, target {s}{unit} for {_fmt_dur(now - new_flameout_since)}.",
                )

    # 6. Cook done (on -> off transition)
    if cfg.get("cookDone") and prev_sample and prev_sample.get("on") and not sample.get("on"):
        dur = _fmt_dur(derived.get("cookSeconds"))
        peak = derived.get("peak")
        pellets = derived.get("pelletsCook")
        parts = [f"Cook complete (duration: {dur}"]
        if peak is not None:
            parts.append(f"peak: {peak}{unit}")
        if pellets is not None:
            parts.append(f"pellets: ~{pellets} lb")
        emit("cook_done", ", ".join(parts) + ").")

    return emitted, new_flameout_since


class TelegramNotifier:
    def __init__(self, bot_token: str = "", chat_id: str = "") -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    async def send(self, text: str) -> tuple[bool, str | None]:
        if not self.configured:
            return False, "Telegram bot token or chat ID is not configured"
        url = TELEGRAM_API.format(token=self.bot_token)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, json={"chat_id": self.chat_id, "text": text})
                resp.raise_for_status()
            logger.info("Telegram alert sent: %s", text.replace("\n", " | "))
            return True, None
        except Exception as exc:
            logger.warning("Telegram alert failed: %s", exc)
            return False, str(exc)
