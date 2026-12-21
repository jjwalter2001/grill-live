"""Unit tests for pure alert evaluation."""

from grill_live.alerts import DEFAULT_ALERT_CONFIG, evaluate_alerts


def _sample(**overrides):
    base = {
        "on": True,
        "grill": 225,
        "set": 225,
        "p1": 150,
        "p2": 140,
        "p3": None,
        "p4": None,
        "p1Target": 203,
        "p2Target": None,
        "errors": [],
    }
    base.update(overrides)
    return base


def test_error_preheat_and_probe_alerts_and_dedupe():
    sample = _sample(p1=203, p2=166, errors=["Out of pellets"])
    derived = {"reachedAt": 100.0, "preheatSeconds": 400, "hopper": {"left": 1.5}}
    emitted, _ = evaluate_alerts(
        sample=sample,
        prev_sample=None,
        derived=derived,
        cook_id=1,
        alert_cfg=DEFAULT_ALERT_CONFIG,
        already_sent=set(),
        now=500.0,
        software_targets={"p2": 165},
    )
    keys = {k for k, _ in emitted}
    assert "error:Out of pellets" in keys
    assert "preheat" in keys
    assert "probe:p1:203" in keys
    assert "probe:p2:165" in keys
    assert "low_hopper" in keys

    # Second pass with already_sent emits nothing.
    emitted2, _ = evaluate_alerts(
        sample=sample,
        prev_sample=None,
        derived=derived,
        cook_id=1,
        alert_cfg=DEFAULT_ALERT_CONFIG,
        already_sent=keys,
        now=502.0,
        software_targets={"p2": 165},
    )
    assert emitted2 == []


def test_flameout_requires_sustained_drop():
    sample = _sample(grill=190, set=225)
    derived = {"reachedAt": 100.0}
    emitted, since = evaluate_alerts(
        sample=sample,
        prev_sample=None,
        derived=derived,
        cook_id=1,
        alert_cfg=DEFAULT_ALERT_CONFIG,
        already_sent={"preheat"},
        now=1000.0,
        flameout_since=None,
    )
    assert emitted == []
    assert since == 1000.0

    # After 5 minutes (300s), flameout fires.
    emitted2, since2 = evaluate_alerts(
        sample=sample,
        prev_sample=None,
        derived=derived,
        cook_id=1,
        alert_cfg=DEFAULT_ALERT_CONFIG,
        already_sent={"preheat"},
        now=1301.0,
        flameout_since=since,
    )
    assert len(emitted2) == 1
    assert emitted2[0][0] == "flameout"
    assert since2 == 1000.0


def test_cook_done_alert_on_power_off():
    prev = _sample(on=True)
    cur = _sample(on=False)
    derived = {"cookSeconds": 7200, "peak": 275, "pelletsCook": 3.2}
    emitted, _ = evaluate_alerts(
        sample=cur,
        prev_sample=prev,
        derived=derived,
        cook_id=1,
        alert_cfg=DEFAULT_ALERT_CONFIG,
        already_sent=set(),
        now=8000.0,
    )
    assert len(emitted) == 1
    assert emitted[0][0] == "cook_done"
    assert "2h 00m" in emitted[0][1]
    assert "275" in emitted[0][1]
