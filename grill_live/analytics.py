"""Pure cook analytics functions (no database, network, or clock access)."""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from typing import Any

RECENT_SECONDS = 3600  # the longest window any figure below looks back over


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


class LidDetector:
    """Detects sudden temp drops while holding at an unchanged set point."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.open: dict[str, Any] | None = None
        self._hold_t: float | None = None
        self._hold_set: int | None = None

    def add(self, t: float, g: float, s: float, fahrenheit: bool) -> None:
        hold_tol = 5 if fahrenheit else 3
        drop_tol = 15 if fahrenheit else 8
        ev = self.open
        if ev is None:
            if g >= s - hold_tol:
                self._hold_t, self._hold_set = t, s
            elif self._hold_t and s == self._hold_set and g <= s - drop_tol and t - self._hold_t <= 120:
                self.open = {"start": self._hold_t, "set": s, "low": g}
            elif s != self._hold_set:
                self._hold_t = None
            return
        ev["low"] = min(ev["low"], g)
        if s != ev["set"]:
            self.open = None
        elif g >= s - hold_tol:
            self.events.append(
                {
                    "at": ev["start"],
                    "recovery": round(t - ev["start"]),
                    "drop": ev["set"] - ev["low"],
                }
            )
            self.open, self._hold_t, self._hold_set = None, t, s


class SetpointProgress:
    """Tracks when the set point last changed and the last set point the grill actually reached."""

    def __init__(self) -> None:
        self.held: int | None = None
        self.changed_at: float | None = None
        self._prev_set: int | None = None

    def add(self, t: float, g: float, s: int, tol: float) -> None:
        if s != self._prev_set:
            self.changed_at, self._prev_set = t, s
        if g >= s - tol:
            self.held = s


class CookTotals:
    """Figures covering a whole cook, updated one reading at a time.

    They never need the earlier readings again, so a cook can outlast the history kept in memory.
    """

    def __init__(self, started_at: float) -> None:
        self.started_at = started_at
        self.last_at: float | None = None
        self.readings = 0
        self.auger_seconds = 0.0
        self.peak: float | None = None
        self.reached_at: float | None = None
        self.preheat_seconds: float | None = None
        self.setpoint = SetpointProgress()
        self.lid = LidDetector()
        self._auger_was_on = False
        self._started_cold: bool | None = None
        self._since_reached = 0
        self._in_zone = 0

    def add(self, r: dict[str, Any]) -> None:
        t, g, s = r["t"], r.get("grill"), r.get("set")
        fahrenheit = r.get("fahrenheit", True)
        if self._auger_was_on and 0 < t - self.last_at < 15:
            self.auger_seconds += t - self.last_at
        self.last_at, self._auger_was_on = t, bool(r.get("auger"))
        self.readings += 1
        if g is None:
            return
        self.peak = g if self.peak is None else max(self.peak, g)
        if not s:
            return
        tol = 5 if fahrenheit else 3
        if self._started_cold is None:
            self._started_cold = g < s - tol
        if self.reached_at is None and g >= s - tol:
            self.reached_at = t
            if self._started_cold:
                self.preheat_seconds = t - self.started_at
        if self.reached_at is not None:
            self._since_reached += 1
            self._in_zone += abs(g - s) <= (10 if fahrenheit else 5.5)
        self.setpoint.add(t, g, s, tol)
        self.lid.add(t, g, s, fahrenheit)

    @property
    def in_zone_percent(self) -> int | None:
        return round(100 * self._in_zone / self._since_reached) if self._since_reached > 10 else None


def heat_demand(cook: list[dict[str, Any]], now: float) -> dict[str, Any] | None:
    """Compare recent auger duty with its median holding pace at the current set point."""
    cur = cook[-1] if cook else {}
    s = cur.get("set")
    if not s or not cur.get("on"):
        return None
    same = []
    for r in reversed(cook):
        if r.get("set") != s or r["t"] < now - RECENT_SECONDS:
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
    rows: Sequence[dict[str, Any]],
    cook: CookTotals | None,
    settings: dict[str, Any],
    link_stats: dict[str, Any],
    wifi_info: dict[str, Any],
    now: float,
    fahrenheit: bool = True,
    software_targets: dict[str, int | None] | None = None,
) -> dict[str, Any]:
    """Compute dashboard summary metrics without side effects.

    ``rows`` are the recent readings, reaching back at least RECENT_SECONDS. ``cook`` holds the
    totals of the open cook, or None when there is none.
    """
    if not rows:
        return {}
    cur = rows[-1]
    win = lambda sec: [r for r in rows if r["t"] >= now - sec]
    duty = lambda rs: round(100 * sum(1 for r in rs if r.get("auger")) / len(rs)) if rs else None

    out: dict[str, Any] = {
        "cookStart": cook.started_at if cook else None,
        "cookSeconds": now - cook.started_at if cook else None,
        "augerDuty5": duty(win(300)),
        "augerDuty15": duty(win(900)),
        "reachedAt": cook.reached_at if cook else None,
        "heldSet": cook.setpoint.held if cook else None,
        "setChangedAt": cook.setpoint.changed_at if cook else None,
    }

    rate = slope_per_min(win(150), "grill")
    out["heatRate"] = None if rate is None else round(rate, 1)
    g, s = cur.get("grill"), cur.get("set")
    eta_gap = 3 if fahrenheit else 2
    if g is not None and s and rate and abs(rate) >= 0.5 and abs(s - g) > eta_gap and (s - g) * rate > 0:
        out["etaSet"] = round((s - g) / rate * 60)

    if cook:
        out["augerOnSeconds"] = round(cook.auger_seconds)
        out["peak"] = cook.peak
        out["readings"] = cook.readings
        if cook.preheat_seconds is not None:
            out["preheatSeconds"] = round(cook.preheat_seconds)
    if cook and cook.reached_at is not None:
        hold = [
            r["grill"] - r["set"]
            for r in win(900)
            if r["t"] >= cook.reached_at and r.get("grill") is not None and r.get("set")
        ]
        if len(hold) > 10:
            out["holdAvgDev"] = round(statistics.fmean(abs(x) for x in hold), 1)
            out["holdSwing"] = [min(hold), max(hold)]
        if cook.in_zone_percent is not None:
            out["inZone"] = cook.in_zone_percent
        events = cook.lid.events
        out["lid"] = {
            "count": len(events),
            "last": events[-1] if events else None,
            "avgRecovery": round(statistics.fmean(e["recovery"] for e in events)) if events else None,
            "openNow": cook.lid.open is not None,
        }

    out["demand"] = heat_demand([r for r in rows if r["t"] >= cook.started_at], now) if cook else None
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
