"""Unit tests for pure alert evaluation."""

import pytest

from grill_live.alert_config import DEFAULT_ALERT_CONFIG, repair_alert_config, update_alert_config
from grill_live.alerts import evaluate_alerts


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
    derived = {"reachedAt": 100.0, "preheatSeconds": 400, "hopper": {"left": 1.5, "at": 50.0}}
    emitted, _ = evaluate_alerts(
        sample=sample,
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
    assert "low_hopper:50" in keys

    # Second pass with already_sent emits nothing.
    emitted2, _ = evaluate_alerts(
        sample=sample,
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
    derived = {"reachedAt": 100.0, "heldSet": 225, "setChangedAt": 0.0}
    emitted, since = evaluate_alerts(
        sample=sample,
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


def test_cook_done_alert_uses_the_finished_cook():
    cook = {"startedAt": 1000.0, "endedAt": 8200.0, "peakTemp": 275.0, "pelletsLbs": 3.2}

    def evaluate(finished_cook, already_sent=frozenset(), **cfg):
        emitted, _ = evaluate_alerts(
            sample=_sample(on=False),
            derived={},
            cook_id=1,
            alert_cfg={**DEFAULT_ALERT_CONFIG, **cfg},
            already_sent=set(already_sent),
            now=8200.0,
            finished_cook=finished_cook,
        )
        return emitted

    assert evaluate(cook) == [("cook_done", "Cook complete (duration: 2h 00m, peak: 275°F, pellets: ~3.2 lb).")]
    assert evaluate(None) == []
    assert evaluate(cook, already_sent={"cook_done"}) == []
    assert evaluate(cook, cookDone=False) == []


def _flameout(grill, now, since=None, **derived):
    return evaluate_alerts(
        sample=_sample(grill=grill, set=300, p1=None, p2=None),
        derived={"reachedAt": 100.0, "heldSet": 250, "setChangedAt": 1000.0, **derived},
        cook_id=1,
        alert_cfg=DEFAULT_ALERT_CONFIG,
        already_sent={"preheat"},
        now=now,
        flameout_since=since,
    )


def test_flameout_waits_for_warmup_after_setpoint_raise():
    # Held 250, raised to 300: still at 249 well past flameoutMinutes is just warming up.
    assert _flameout(grill=249, now=1000.0) == ([], None)
    assert _flameout(grill=249, now=2799.0) == ([], None)


def test_flameout_fires_when_new_setpoint_not_reached_after_warmup():
    emitted, since = _flameout(grill=249, now=2800.0)
    assert emitted == []
    assert since == 2800.0
    emitted, _ = _flameout(grill=249, now=3100.0, since=since)
    assert [k for k, _ in emitted] == ["flameout"]


def test_flameout_during_warmup_still_caught_below_previous_setpoint():
    emitted, since = _flameout(grill=220, now=1100.0)
    assert emitted == []
    assert since == 1100.0
    emitted, _ = _flameout(grill=200, now=1400.0, since=since)
    assert [k for k, _ in emitted] == ["flameout"]


def test_flameout_warmup_ends_once_new_setpoint_held():
    _, since = _flameout(grill=270, now=1600.0, heldSet=300)
    assert since == 1600.0


def test_low_hopper_alerts_again_after_a_refill():
    def evaluate(filled_at, already_sent):
        emitted, _ = evaluate_alerts(
            sample=_sample(p1=None, p2=None),
            derived={"hopper": {"left": 1.0, "at": filled_at}},
            cook_id=1,
            alert_cfg={**DEFAULT_ALERT_CONFIG, "notReached": False},
            already_sent=already_sent,
            now=5000.0,
        )
        return {k for k, _ in emitted}

    first = evaluate(100.0, set())
    assert len(first) == 1
    assert evaluate(100.0, first) == set()
    assert len(evaluate(4000.0, first)) == 1


@pytest.mark.parametrize(
    ("overrides", "now", "fires"),
    [
        ({}, 2799.0, False),
        ({}, 2800.0, True),
        ({"heatRate": 0.4}, 2800.0, True),
        ({"heatRate": 3.0}, 2800.0, False),  # slow, but getting there
        ({"setChangedAt": 2000.0}, 2800.0, False),  # a new set point gets the full time
        ({"reachedAt": 1500.0, "heldSet": 225}, 2800.0, False),  # from here on it is a flameout
    ],
)
def test_not_reaching_temperature(overrides, now, fires):
    emitted, _ = evaluate_alerts(
        sample=_sample(grill=120, p1=None, p2=None),
        derived={"cookStart": 1000.0, "setChangedAt": 1000.0, "reachedAt": None, "heatRate": None, **overrides},
        cook_id=1,
        alert_cfg=DEFAULT_ALERT_CONFIG,
        already_sent={"preheat"},
        now=now,
    )
    assert [k for k, _ in emitted] == (["not_reached"] if fires else [])


@pytest.mark.parametrize("patch", [{"lowHopperLbs": "lots"}, {"flameoutMinutes": float("nan")}, {"flameoutDrop": -5}, {"typo": 1}])
def test_bad_alert_settings_are_refused(patch):
    with pytest.raises(ValueError, match=f"alertConfig.{next(iter(patch))}"):
        update_alert_config(DEFAULT_ALERT_CONFIG, patch)


def test_bad_stored_alert_settings_fall_back_to_defaults():
    stored = {"flameoutDrop": 40, "lowHopperLbs": "lots", "lostContactMinutes": None, "old": 1, "preheat": False}
    assert repair_alert_config(stored) == {**DEFAULT_ALERT_CONFIG, "flameoutDrop": 40, "preheat": False}
    assert repair_alert_config("nonsense") == DEFAULT_ALERT_CONFIG
