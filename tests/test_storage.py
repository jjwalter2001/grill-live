"""Unit tests for SQLite Storage layer."""

from grill_live.storage import COOK_RESUME_GAP_SECONDS, Storage


def _row(t: float, on: bool = True, grill: int = 225, auger: bool = False):
    return {
        "t": t,
        "on": on,
        "grill": grill,
        "set": 225,
        "p1": 150,
        "p2": None,
        "p3": None,
        "p4": None,
        "smoker": grill,
        "p1Target": 203,
        "p2Target": None,
        "fan": on,
        "auger": auger,
        "igniter": False,
        "light": False,
        "prime": False,
        "fahrenheit": True,
        "errors": [],
    }


def test_cook_open_resume_and_close_after_three_off_polls():
    s = Storage(":memory:")
    try:
        cid1 = s.record_reading(_row(1000.0, on=True, grill=220, auger=True), model="PB850PS2", board="PBL")
        cid2 = s.record_reading(_row(1002.0, on=True, grill=235, auger=False), model="PB850PS2", board="PBL")
        assert cid1 is not None and cid1 == cid2

        # 1 or 2 off glitches do not close the cook.
        s.record_reading(_row(1004.0, on=False, grill=230))
        s.record_reading(_row(1006.0, on=False, grill=228))
        assert s.active_cook_id == cid1

        # 3rd consecutive off closes the cook and writes summary stats.
        s.record_reading(_row(1008.0, on=False, grill=225))
        assert s.active_cook_id is None
        cook = s.get_cook(cid1)
        assert cook is not None
        assert cook["endedAt"] == 1008.0
        assert cook["peakTemp"] == 235
        assert cook["augerOnSeconds"] == 2.0

        # A new ON reading after a close starts a new cook.
        cid3 = s.record_reading(_row(1100.0, on=True, grill=180))
        assert cid3 != cid1
    finally:
        s.close()


def test_stale_open_cook_closes_after_resume_gap():
    s = Storage(":memory:")
    try:
        cid1 = s.record_reading(_row(1000.0, on=True, grill=225))
        cid2 = s.record_reading(_row(1000.0 + COOK_RESUME_GAP_SECONDS + 10, on=True, grill=190))
        assert cid2 != cid1
        assert s.get_cook(cid1)["endedAt"] == 1000.0
    finally:
        s.close()


def test_readings_dedupe_and_settings_audit_alerts():
    s = Storage(":memory:")
    try:
        s.record_reading(_row(2000.0, on=True, grill=225))
        s.record_reading(_row(2000.0, on=True, grill=226))
        assert len(s.get_readings()) == 1

        s.set_setting("lbPerAugerHour", 3.5)
        assert s.get_settings()["lbPerAugerHour"] == 3.5

        s.log_command("token", "set_grill_temp", {"temp": 250}, True, ts=2001.0)
        audit = s.list_command_audit()
        assert len(audit) == 1
        assert audit[0]["command"] == "set_grill_temp"
        assert audit[0]["ok"] is True

        assert s.record_alert(1, "preheat", "Preheated!", ts=2002.0) is True
        assert s.record_alert(1, "preheat", "Preheated!", ts=2004.0) is False
        assert "preheat" in s.get_sent_alert_keys(1)
    finally:
        s.close()


def test_update_cook_name_and_notes():
    s = Storage(":memory:")
    try:
        cid = s.record_reading(_row(3000.0, on=True, grill=250))
        updated = s.update_cook(cid, name="Pork shoulder", notes="Hickory pellets")
        assert updated is not None
        assert updated["name"] == "Pork shoulder"
        assert updated["notes"] == "Hickory pellets"
    finally:
        s.close()
