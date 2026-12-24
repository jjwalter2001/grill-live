"""Pure cook analytics functions (no database, network, or clock access)."""

from __future__ import annotations

import math
import statistics
from typing import Any


def slope_per_min(rows: list[dict[str, Any]], key: str) -> float | None:
    pts = [(r["t"], r[key]) for r in rows if r.get(key) is not None]
    if len(pts) < 5 or pts[-1][0] - pts[0][0] < 30:
        return None
    t0 = pts[0][0]
    xs = [(t - t0) / 60 for t, _ in pts]
    ys = [v for _, v in pts]
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return None if den == 0 else sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def auger_rhythm(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    ons, offs = [], []
    for a, b in zip(rows, rows[1:]):
        if b["t"] - a["t"] > 15:
            continue
        if b.get("auger") and not a.get("auger"):
            ons.append(b["t"])
        elif a.get("auger") and not b.get("auger"):
            offs.append(b["t"])
    feeds = []
    for t_on in ons:
        t_off = next((t for t in offs if t > t_on), None)
        if t_off:
            feeds.append(t_off - t_on)
    periods = [y - x for x, y in zip(ons, ons[1:])]
    if len(feeds) < 2 or not periods:
        return None
    span = rows[-1]["t"] - rows[0]["t"]
    return {
        "on": round(statistics.fmean(feeds), 1),
        "every": round(statistics.fmean(periods), 1),
        "perMin": round(len(ons) / span * 60, 1) if span > 0 else None,
        "count": len(ons),
    }


def lid_events(
    cook: list[dict[str, Any]],
    fahrenheit: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Detect sudden temp drops while holding at an unchanged set point."""
    hold_tol = 5 if fahrenheit else 3
    drop_tol = 15 if fahrenheit else 8
    events: list[dict[str, Any]] = []
    ev: dict[str, Any] | None = None
    hold_t: float | None = None
    hold_set: int | None = None
    for r in cook:
        g, s = r.get("grill"), r.get("set")
        if g is None or not s:
            continue
        if ev is None:
            if g >= s - hold_tol:
                hold_t, hold_set = r["t"], s
            elif hold_t and s == hold_set and g <= s - drop_tol and r["t"] - hold_t <= 120:
                ev = {"start": hold_t, "set": s, "low": g}
            elif s != hold_set:
                hold_t = None
        else:
            ev["low"] = min(ev["low"], g)
            if s != ev["set"]:
                ev = None
            elif g >= s - hold_tol:
                events.append(
                    {
                        "at": ev["start"],
                        "recovery": round(r["t"] - ev["start"]),
                        "drop": ev["set"] - ev["low"],
                    }
                )
                ev, hold_t, hold_set = None, r["t"], s
    return events, ev


def setpoint_progress(cook: list[dict[str, Any]], tol: float) -> dict[str, Any]:
    """Track when the set point last changed and the last set point the grill actually reached."""
    changed_at: float | None = None
    held: int | None = None
    prev_set: int | None = None
    for r in cook:
        g, s = r.get("grill"), r.get("set")
        if g is None or not s:
            continue
        if s != prev_set:
            changed_at, prev_set = r["t"], s
        if g >= s - tol:
            held = s
    return {"heldSet": held, "setChangedAt": changed_at}


def heat_demand(cook: list[dict[str, Any]], now: float) -> dict[str, Any] | None:
    """Compare recent auger duty with its median holding pace at the current set point."""
    cur = cook[-1] if cook else {}
    s = cur.get("set")
    if not s or not cur.get("on"):
        return None
    same = []
    for r in reversed(cook):
        if r.get("set") != s or r["t"] < now - 3600:
            break
        same.append(r)
    same.reverse()
    buckets: dict[int, list[dict[str, Any]]] = {}
    for r in same:
        if r["t"] < now - 90:
            buckets.setdefault(int((r["t"] - same[0]["t"]) // 60), []).append(r)
    minutes = [
        sum(1 for r in b if r.get("auger")) / len(b)
        for b in buckets.values()
        if len(b) >= 10 and all(r.get("grill") == s for r in b)
    ]
    recent = [r for r in same if r["t"] >= now - 90]
    if len(minutes) < 5 or len(recent) < 10:
        return {"learning": True, "minutes": len(minutes)}
    base = statistics.median(minutes)
    if base <= 0:
        return None
    duty = sum(1 for r in recent if r.get("auger")) / len(recent)
    ratio = duty / base
    level = (
        "coasting"
        if ratio < 0.75
        else "steady"
        if ratio < 1.2
        else "working harder"
        if ratio < 1.45
        else "losing heat"
    )
    return {
        "ratio": round(ratio, 2),
        "duty": round(duty * 100),
        "baseline": round(base * 100),
        "level": level,
    }


def compute_derived(
    rows: list[dict[str, Any]],
    settings: dict[str, Any],
    link_stats: dict[str, Any],
    wifi_info: dict[str, Any],
    now: float,
    fahrenheit: bool = True,
    cook_start: float | None = None,
    software_targets: dict[str, int | None] | None = None,
) -> dict[str, Any]:
    """Compute dashboard summary metrics from readings without side effects."""
    if not rows:
        return {}
    cur = rows[-1]
    start = cook_start
    if start is None:
        for r in reversed(rows):
            if not r.get("on"):
                break
            start = r["t"]
    cook = [r for r in rows if start is not None and r["t"] >= start]
    win = lambda sec: [r for r in rows if r["t"] >= now - sec]
    duty = lambda rs: round(100 * sum(1 for r in rs if r.get("auger")) / len(rs)) if rs else None

    out: dict[str, Any] = {
        "cookStart": start,
        "cookSeconds": (now - start) if start is not None else None,
        "augerDuty5": duty(win(300)),
        "augerDuty15": duty(win(900)),
    }
    if cook:
        dt = [b["t"] - a["t"] for a, b in zip(cook, cook[1:])]
        out["augerOnSeconds"] = round(sum(d for d, a in zip(dt, cook) if a.get("auger") and d < 15))
        grills = [r["grill"] for r in cook if r.get("grill") is not None]
        out["peak"] = max(grills) if grills else None
        out["readings"] = len(cook)

    rate = slope_per_min(win(150), "grill")
    out["heatRate"] = None if rate is None else round(rate, 1)
    g, s = cur.get("grill"), cur.get("set")
    eta_gap = 3 if fahrenheit else 2
    if g is not None and s and rate and abs(rate) >= 0.5 and abs(s - g) > eta_gap and (s - g) * rate > 0:
        out["etaSet"] = round((s - g) / rate * 60)

    preheat_tol = 5 if fahrenheit else 3
    zone_tol = 10 if fahrenheit else 5.5
    reached = None
    for r in cook:
        if r.get("grill") is not None and r.get("set") and r["grill"] >= r["set"] - preheat_tol:
            reached = r["t"]
            break
    out["reachedAt"] = reached
    out.update(setpoint_progress(cook, tol=preheat_tol))
    first = next((r for r in cook if r.get("grill") is not None and r.get("set")), None)
    if reached is not None and start is not None and first and first["grill"] < first["set"] - preheat_tol:
        out["preheatSeconds"] = round(reached - start)
    if reached is not None and start is not None:
        hold = [
            r["grill"] - r["set"]
            for r in cook
            if r["t"] >= max(reached, now - 900) and r.get("grill") is not None and r.get("set")
        ]
        if len(hold) > 10:
            out["holdAvgDev"] = round(statistics.fmean(abs(x) for x in hold), 1)
            out["holdSwing"] = [min(hold), max(hold)]
        since = [r for r in cook if r["t"] >= reached and r.get("grill") is not None and r.get("set")]
        if len(since) > 10:
            out["inZone"] = round(100 * sum(1 for r in since if abs(r["grill"] - r["set"]) <= zone_tol) / len(since))
        events, open_now = lid_events(cook, fahrenheit=fahrenheit)
        out["lid"] = {
            "count": len(events),
            "last": events[-1] if events else None,
            "avgRecovery": round(statistics.fmean(e["recovery"] for e in events)) if events else None,
            "openNow": open_now is not None,
        }

    out["demand"] = heat_demand(cook, now)
    out["rhythm"] = auger_rhythm(win(900))
    lph = float(settings.get("lbPerAugerHour", 4.0))
    if out.get("augerOnSeconds") is not None:
        out["pelletsCook"] = round(out["augerOnSeconds"] / 3600 * lph, 2)
    if out["augerDuty15"] is not None and cur.get("on"):
        out["burnRate"] = round(out["augerDuty15"] / 100 * lph, 2)
    hop = settings.get("hopper")
    if hop:
        left = hop["lbs"] - (settings.get("augerTotal", 0.0) - hop["augerAtFill"]) / 3600 * lph
        out["hopper"] = {"left": round(max(0.0, left), 1), "filled": hop["lbs"], "at": hop["at"]}
        if out.get("burnRate"):
            out["hopper"]["emptyIn"] = round(max(0.0, left) / out["burnRate"] * 3600)
    out["lbPerAugerHour"] = lph

    sw_targets = software_targets or settings.get("softwareTargets") or {}
    probes: dict[str, dict[str, Any]] = {}
    for key, target_key in (("p1", "p1Target"), ("p2", "p2Target"), ("p3", None), ("p4", None)):
        if cur.get(key) is None:
            continue
        pr = slope_per_min(win(600), key)
        info: dict[str, Any] = {"rate": None if pr is None else round(pr, 2)}
        tgt = cur.get(target_key) if target_key else None
        if tgt is None:
            sw = sw_targets.get(key)
            tgt = int(sw) if sw is not None else None
        if tgt is not None:
            info["target"] = tgt
        if tgt and pr and pr > 0.05 and cur[key] < tgt:
            info["eta"] = round((tgt - cur[key]) / pr * 60)
        probes[key] = info
    out["probes"] = probes

    rtts = sorted(link_stats.get("rtt", ()))
    ok = int(link_stats.get("ok", 0))
    fail = int(link_stats.get("fail", 0))
    total = ok + fail
    out["link"] = {
        "rttAvg": round(statistics.fmean(rtts)) if rtts else None,
        "rttP95": round(rtts[math.ceil(len(rtts) * 0.95) - 1]) if len(rtts) >= 20 else None,
        "reliability": round(100 * ok / total, 1) if total else None,
        "polls": total,
    }
    out["wifi"] = dict(wifi_info)
    return out
