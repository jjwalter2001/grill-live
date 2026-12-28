"""Unit tests for the cook tracker."""

import sqlite3

import pytest

from grill_live.cooks import COOK_RESUME_GAP_SECONDS, CookClosed, CookOpened, CookTracker
from grill_live.storage import Storage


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
    tracker = CookTracker(s)
    try:
        cid1 = tracker.record(_row(1000.0, on=True, grill=220, auger=True), model="PB850PS2", board="PBL").cook_id
        cid2 = tracker.record(_row(1002.0, on=True, grill=235, auger=False), model="PB850PS2", board="PBL").cook_id
        assert cid1 is not None and cid1 == cid2

        # 1 or 2 off glitches do not close the cook.
        tracker.record(_row(1004.0, on=False, grill=230))
        tracker.record(_row(1006.0, on=False, grill=228))
        assert tracker.cook_id == cid1

        # 3rd consecutive off closes the cook and writes summary stats.
        tracker.record(_row(1008.0, on=False, grill=225))
        assert tracker.cook_id is None
        cook = s.get_cook(cid1)
        assert cook is not None
        assert cook["endedAt"] == 1008.0
        assert cook["peakTemp"] == 235
        assert cook["augerOnSeconds"] == 2.0

        # A new ON reading after a close starts a new cook.
        cid3 = tracker.record(_row(1100.0, on=True, grill=180)).cook_id
        assert cid3 != cid1
    finally:
        s.close()


def test_stale_open_cook_closes_after_resume_gap():
    s = Storage(":memory:")
    tracker = CookTracker(s)
    try:
        cid1 = tracker.record(_row(1000.0, on=True, grill=225)).cook_id
        cid2 = tracker.record(_row(1000.0 + COOK_RESUME_GAP_SECONDS + 10, on=True, grill=190)).cook_id
        assert cid2 != cid1
        assert s.get_cook(cid1)["endedAt"] == 1000.0
    finally:
        s.close()


def test_events_and_filing_of_each_reading():
    s = Storage(":memory:")
    tracker = CookTracker(s)
    try:
        cold = tracker.record(_row(990.0, on=False, grill=60))
        assert (cold.recorded, cold.cook_id, cold.events) == (False, None, ())

        first = tracker.record(_row(1000.0))
        cook = first.cook_id
        assert first.events == (CookOpened(cook),)
        assert tracker.record(_row(1002.0)).events == ()

        off = [tracker.record(_row(t, on=False)) for t in (1004.0, 1006.0, 1008.0)]
        assert [o.cook_id for o in off] == [cook] * 3
        assert [o.events for o in off] == [(), (), (CookClosed(cook, "off"),)]

        # The cool-down belongs to the cook that just ended, without reopening it.
        cooling = tracker.record(_row(1010.0, on=False, grill=150), cooling=True)
        assert (cooling.recorded, cooling.cook_id, cooling.events) == (True, cook, ())
        assert s.get_cook(cook)["endedAt"] == 1008.0

        second = tracker.record(_row(1100.0))
        late = tracker.record(_row(1100.0 + COOK_RESUME_GAP_SECONDS + 1))
        assert late.events == (CookClosed(second.cook_id, "gap"), CookOpened(late.cook_id))
    finally:
        s.close()


def test_open_cook_and_its_totals_survive_a_restart():
    s = Storage(":memory:")
    try:
        before = CookTracker(s)
        for i in range(100):
            before.record(_row(1000.0 + i * 2, grill=100 + i * 2, auger=i % 2 == 0))
        after = CookTracker(s)
        assert after.cook_id == before.cook_id
        for name in ("started_at", "last_at", "readings", "auger_seconds", "peak", "reached_at", "preheat_seconds"):
            assert getattr(after.totals, name) == getattr(before.totals, name), name
        assert after.totals.auger_seconds == 100.0
    finally:
        s.close()


def test_failed_write_leaves_tracker_and_database_in_step(monkeypatch):
    s = Storage(":memory:")
    tracker = CookTracker(s)

    def full_disk(*_):
        raise sqlite3.OperationalError("database or disk is full")

    try:
        with monkeypatch.context() as m:
            m.setattr(s, "insert_reading", full_disk)
            with pytest.raises(sqlite3.OperationalError):
                tracker.record(_row(1000.0))
        assert tracker.cook_id is None
        assert s.list_cooks() == []
        assert tracker.record(_row(1002.0)).cook_id == s.list_cooks()[0]["id"]
    finally:
        s.close()


def test_cook_ends_at_its_last_reading_when_the_grill_is_off_after_downtime():
    s = Storage(":memory:")
    try:
        cook_id = CookTracker(s).record(_row(1000.0)).cook_id
        after = CookTracker(s)
        three_days = 3 * 24 * 3600.0
        tracked = after.record(_row(1000.0 + three_days, on=False))
        assert tracked.events == (CookClosed(cook_id, "gap"),)
        assert not tracked.recorded
        assert after.cook_id is None
        assert s.get_cook(cook_id)["endedAt"] == 1000.0
    finally:
        s.close()
