"""Unit tests for pure cook analytics."""

from grill_live.analytics import CookTotals, LidDetector, compute_derived, heat_demand


def _cook(rows, fahrenheit=True):
    cook = CookTotals(rows[0]["t"])
    for r in rows:
        cook.add({**r, "fahrenheit": fahrenheit})
    return cook


def lid_events(rows, fahrenheit):
    lid = LidDetector()
    for r in rows:
        lid.add(r["t"], r["grill"], r["set"], fahrenheit)
    return lid.events, lid.open


def test_lid_event_detected_and_setpoint_change_ignored_f():
    rows, t = [], 0.0
    seq = [(225, 225)] * 5 + [(200, 225), (205, 225), (222, 225)] + [(225, 275), (240, 275), (271, 275)]
    for g, s in seq:
        rows.append({"t": t, "grill": g, "set": s})
        t += 20
    events, open_now = lid_events(rows, fahrenheit=True)
    assert len(events) == 1
    assert events[0]["drop"] == 25
    assert open_now is None


def test_lid_event_celsius_thresholds():
    rows, t = [], 0.0
    # 107C set, drops 9C to 98C (triggers Celsius 8C drop threshold), recovers to 105C
    seq = [(107, 107)] * 5 + [(98, 107), (100, 107), (105, 107)]
    for g, s in seq:
        rows.append({"t": t, "grill": g, "set": s})
        t += 20
    events, open_now = lid_events(rows, fahrenheit=False)
    assert len(events) == 1
    assert events[0]["drop"] == 9
    assert open_now is None


def _make_cook(minutes: int, recent_duty: float, set_temp: int = 350):
    rows, t = [], 0.0
    for _ in range(minutes):
        for i in range(30):
            rows.append({"t": t, "on": True, "set": set_temp, "grill": set_temp, "auger": i % 5 < 2})
            t += 2
    for i in range(45):
        rows.append({"t": t, "on": True, "set": set_temp, "grill": set_temp, "auger": (i % 20) < recent_duty * 20})
        t += 2
    return rows, t


def test_heat_demand_losing_heat():
    rows, now = _make_cook(10, 0.6)
    d = heat_demand(rows, now)
    assert d is not None
    assert d["baseline"] == 40
    assert d["level"] == "losing heat"


def test_heat_demand_steady_and_learning():
    rows, now = _make_cook(10, 0.4)
    assert heat_demand(rows, now)["level"] == "steady"
    rows, now = _make_cook(3, 0.6)
    assert heat_demand(rows, now)["learning"] is True


def test_heat_demand_new_set_temp_starts_over():
    rows, now = _make_cook(10, 0.4)
    later, now2 = _make_cook(2, 0.4, set_temp=225)
    for r in later:
        r["t"] += now
    assert heat_demand(rows + later, now + now2)["learning"] is True


def test_compute_derived_without_an_open_cook():
    rows = [{"t": 1000.0 + i * 2, "on": False, "grill": 200 - i, "set": 225, "auger": False} for i in range(30)]
    d = compute_derived(rows, None, {}, {"ok": 1, "fail": 0, "rtt": []}, {}, 1060.0)
    assert d["cookStart"] is None and d["cookSeconds"] is None and d["reachedAt"] is None
    assert d["heatRate"] < 0
    assert "peak" not in d and "lid" not in d and "pelletsCook" not in d


def test_compute_derived_ignores_cookboot_and_uses_software_probe_target():
    rows = []
    t = 5000.0
    for i in range(20):
        rows.append(
            {
                "t": t + i * 2,
                "on": True,
                "grill": 180,
                "set": 180,
                "p1": 100 + i,
                "p2": 100 + i,
                "p1Target": None,
                "p2Target": None,
                "auger": i % 2 == 0,
            }
        )
    now = t + 40
    settings = {"lbPerAugerHour": 4.0, "augerTotal": 100.0, "cookBoot": 1000.0}
    d = compute_derived(
        rows=rows,
        cook=_cook(rows),
        settings=settings,
        link_stats={"ok": 20, "fail": 0, "rtt": [500]},
        wifi_info={"rssi": -58},
        now=now,
        fahrenheit=True,
        software_targets={"p2": 165},
    )
    assert d["cookStart"] == 5000.0
    assert d["cookSeconds"] == 40.0
    assert d["probes"]["p2"]["target"] == 165
    assert d["probes"]["p2"]["eta"] is not None
    assert "target" not in d["probes"]["p1"]


def test_compute_derived_celsius_in_zone_tolerance():
    # 7C off in Celsius exceeds +-5.5C tolerance (whereas it would pass +-10F).
    rows = [
        {"t": 1000.0 + i * 2, "on": True, "grill": 107 if i >= 1 else 100, "set": 100, "auger": False}
        for i in range(15)
    ]
    d_c = compute_derived(
        rows, _cook(rows, fahrenheit=False), {}, {"ok": 1, "fail": 0, "rtt": []}, {}, 1030.0, fahrenheit=False
    )
    d_f = compute_derived(rows, _cook(rows), {}, {"ok": 1, "fail": 0, "rtt": []}, {}, 1030.0, fahrenheit=True)
    assert d_c["inZone"] < 20
    assert d_f["inZone"] == 100


def _setpoint_rows(seq):
    return [{"t": i * 60.0, "grill": g, "set": s} for i, (g, s) in enumerate(seq)]


def setpoint_progress(rows, tol):
    # Through CookTotals, which skips readings without temperatures and uses the 5 degree F tolerance.
    assert tol == 5
    progress = _cook(rows).setpoint
    return {"heldSet": progress.held, "setChangedAt": progress.changed_at}


def test_setpoint_progress_tracks_last_held_setpoint():
    preheating = [(70, 250), (150, 250)]
    assert setpoint_progress(_setpoint_rows(preheating), tol=5) == {"heldSet": None, "setChangedAt": 0.0}

    held = preheating + [(246, 250), (240, 250)]
    assert setpoint_progress(_setpoint_rows(held), tol=5) == {"heldSet": 250, "setChangedAt": 0.0}

    # Raised twice without reaching 275: 250 is still the last setpoint held.
    raised = held + [(249, 275), (251, 300)]
    assert setpoint_progress(_setpoint_rows(raised), tol=5) == {"heldSet": 250, "setChangedAt": 300.0}

    reached = raised + [(None, None), (296, 300)]
    assert setpoint_progress(_setpoint_rows(reached), tol=5) == {"heldSet": 300, "setChangedAt": 300.0}
