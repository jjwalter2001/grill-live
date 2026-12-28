"""Pure alert evaluation."""

from __future__ import annotations

from typing import Any

from grill_live.alert_config import DEFAULT_ALERT_CONFIG

# Below this rate (degrees F per minute) the grill counts as no longer warming up.
CLIMBING_RATE = 1.0


def fmt_dur(seconds: float | None) -> str:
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


def cook_done_message(cook: dict[str, Any], unit: str) -> str:
    parts = [f"Cook complete (duration: {fmt_dur(cook['endedAt'] - cook['startedAt'])}"]
    if cook.get("peakTemp") is not None:
        parts.append(f"peak: {cook['peakTemp']:.0f}{unit}")
    if cook.get("pelletsLbs") is not None:
        parts.append(f"pellets: ~{cook['pelletsLbs']} lb")
    return ", ".join(parts) + ")."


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
    derived: dict[str, Any],
    cook_id: int | None,
    alert_cfg: dict[str, Any] | None,
    already_sent: set[str],
    now: float,
    fahrenheit: bool = True,
    flameout_since: float | None = None,
    software_targets: dict[str, int | None] | None = None,
    finished_cook: dict[str, Any] | None = None,
) -> tuple[list[tuple[str, str]], float | None]:
    """Evaluate cook alert conditions. Pure function returning (alerts, flameout_since).

    ``finished_cook`` is the stored cook when this reading was the one that closed it.
    """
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
                f"Grill preheated to {set_temp}{unit} (cook time: {fmt_dur(derived.get('preheatSeconds'))}).",
            )

    # 3. Set point never reached, such as after a failed ignition the grill does not report
    if cfg.get("notReached") and sample.get("on") and derived.get("reachedAt") is None:
        g, s = sample.get("grill"), sample.get("set")
        since = max(derived.get("cookStart") or now, derived.get("setChangedAt") or 0.0)
        climbing = (derived.get("heatRate") or 0.0) >= (CLIMBING_RATE if fahrenheit else CLIMBING_RATE / 1.8)
        if g is not None and s and not climbing and now - since >= float(cfg["notReachedMinutes"]) * 60.0:
            emit(
                "not_reached",
                f"Grill is not reaching {s}{unit}: at {g}{unit} after {fmt_dur(now - since)} and not climbing. "
                "Check the fire and the pellets.",
            )

    # 4. Probe targets reached (native or software target)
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

    # 5. Low hopper. The key holds the fill time, so a refill arms the alert again.
    hopper = derived.get("hopper")
    if cfg.get("lowHopper") and hopper is not None:
        threshold = float(cfg.get("lowHopperLbs", 2.0))
        left = float(hopper["left"])
        if left <= threshold:
            emit(
                f"low_hopper:{int(hopper['at'])}",
                f"Low pellet hopper: approximately {left:.1f} lb remaining.",
            )

    # 6. Sustained flameout after preheat, allowing for warm-up to a raised set point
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
                    f"Possible flameout: grill at {g}{unit}, target {s}{unit} for {fmt_dur(now - new_flameout_since)}.",
                )

    # 7. Cook done
    if cfg.get("cookDone") and finished_cook is not None:
        emit("cook_done", cook_done_message(finished_cook, unit))

    return emitted, new_flameout_since
