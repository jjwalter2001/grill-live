"""Unit tests for SQLite Storage layer."""

import sqlite3

from grill_live.storage import Storage


def _row(t: float, grill: int = 225):
    return {"t": t, "on": True, "grill": grill, "set": 225, "auger": False, "errors": []}


def test_readings_dedupe_and_settings_audit_alerts():
    s = Storage(":memory:")
    try:
        assert s.insert_reading(None, _row(2000.0, grill=225)) is True
        assert s.insert_reading(None, _row(2000.0, grill=226)) is False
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
        cid = s.open_cook(3000.0, "PB850PS2", "PBL", 250)
        updated = s.update_cook(cid, name="Pork shoulder", notes="Hickory pellets")
        assert updated is not None
        assert updated["name"] == "Pork shoulder"
        assert updated["notes"] == "Hickory pellets"
    finally:
        s.close()


# alert_log as created by releases up to 0.2.4, which never set user_version.
_OLD_ALERT_LOG = """
CREATE TABLE alert_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cook_id INTEGER,
    ts REAL NOT NULL,
    alert_key TEXT NOT NULL,
    message TEXT NOT NULL,
    UNIQUE(cook_id, alert_key)
);
"""


def test_old_database_is_migrated_without_resending_alerts(tmp_path):
    db = str(tmp_path / "old.db")
    s = Storage(db)
    cook_id = s.open_cook(1000.0, "PB850PS2", "PBL", 220)
    s.insert_reading(cook_id, _row(1000.0))
    s.close()
    conn = sqlite3.connect(db)
    conn.executescript("DROP TABLE alert_log;" + _OLD_ALERT_LOG + "PRAGMA user_version = 0;")
    old_insert = "INSERT OR IGNORE INTO alert_log(cook_id, ts, alert_key, message) VALUES(?, ?, ?, ?)"
    conn.execute(old_insert, (cook_id, 1001.0, "preheat", "Preheated!"))
    conn.commit()
    conn.close()

    for _ in range(2):  # the second open must find nothing left to do
        s = Storage(db)
        try:
            assert s.get_open_cook()["id"] == cook_id
            assert len(s.get_readings()) == 1
            assert s.pending_alerts() == []
            assert [(a["alertKey"], a["delivery"]) for a in s.list_alerts()] == [("preheat", "sent")]
        finally:
            s.close()

    # An older release can still write to the migrated file.
    conn = sqlite3.connect(db)
    conn.execute(old_insert, (cook_id, 1002.0, "flameout", "Flameout"))
    conn.commit()
    conn.close()


def test_get_readings_until():
    s = Storage(":memory:")
    try:
        for t in (1000.0, 1002.0, 1004.0):
            s.insert_reading(None, _row(t))
        assert [r["t"] for r in s.get_readings(since=1000.0, until=1004.0)] == [1002.0]
    finally:
        s.close()
