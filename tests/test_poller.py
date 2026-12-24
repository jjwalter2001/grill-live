"""Unit tests for GrillPoller: idle backoff, lost contact, cook summary and loop health."""

import asyncio
import time

from grill_live.config import AppConfig
from grill_live.grill.base import Capabilities
from grill_live.poller import GrillPoller
from grill_live.storage import Storage


class ScriptedGrillClient:
    def __init__(self) -> None:
        self.state: dict = {}
        self.wifi_scans = 0
        self.info_calls = 0
        self.last_raw = None

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def capabilities(self, fahrenheit: bool = True) -> Capabilities:
        return Capabilities(model="PB850PS2", board="PBL", meat_probes=2, temp_increments=[180, 190])

    async def get_state(self):
        self.last_raw = dict(self.state)
        return dict(self.state)

    async def get_info(self):
        self.info_calls += 1
        return {"id": "PBL-TEST", "model": "PB850PS2", "board": "PBL", "ram_free": 55000}

    async def get_probe_targets(self):
        return {}

    async def start_wifi_scan(self):
        self.wifi_scans += 1

    async def get_wifi_scan_status(self):
        return {"results": []}

    async def set_grill_temperature(self, temp: int) -> int:
        return temp

    async def set_probe_target(self, probe: int, temp: int) -> None:
        pass

    async def turn_grill_off(self) -> None:
        pass

    async def set_light(self, on: bool) -> None:
        pass

    async def set_primer_motor(self, on: bool) -> None:
        pass


def _state(on: bool, fan: bool, grill: int, fahrenheit: bool = True) -> dict:
    return {
        "on": on,
        "fan": fan,
        "auger": on,
        "igniter": False,
        "light": False,
        "prime": False,
        "grill": grill,
        "set": 180,
        "smoker": grill,
        "p1": None,
        "p2": None,
        "p3": None,
        "p4": None,
        "p1Target": 50,
        "p2Target": None,
        "fahrenheit": fahrenheit,
        "errors": [],
    }


async def test_idle_backoff_records_cooldown_until_below_100f():
    client = ScriptedGrillClient()
    storage = Storage(":memory:")
    cfg = AppConfig(
        grill_host="192.168.86.50",
        model="PB850PS2",
        local_only=True,
        interval=2.0,
        idle_interval=30.0,
        idle_temp_f=100,
        wifi_scan_every=600,
        db_path=":memory:",
    )
    try:
        poller = GrillPoller(cfg, client, storage)
        # Pretend a Wi-Fi scan ran recently so step 1-3 don't pause for 6s
        poller._scan["last"] = 990.0

        # 1. Active cook
        client.state = _state(on=True, fan=True, grill=180)
        await poller.poll_once(now=1000.0)
        cook1_id = poller.tracker.cook_id
        assert cook1_id is not None
        assert poller.is_idle() is False
        assert poller.is_cooling() is False
        assert poller.current_interval() == 2.0
        assert len(storage.get_readings()) == 1

        # 2. Three off polls while cooling (fan on, 150F) close cook1 but keep recording
        client.state = _state(on=False, fan=True, grill=150)
        for i in range(3):
            await poller.poll_once(now=1002.0 + i * 2)
        assert poller.tracker.cook_id is None
        cook1 = storage.get_cook(cook1_id)
        assert cook1 is not None and cook1["endedAt"] == 1006.0
        assert poller.is_cooling() is True
        assert poller.is_idle() is False
        assert poller.current_interval() == 2.0
        assert len(storage.get_readings(cook_id=cook1_id)) == 4

        # 3. Fan off but still >= 100F (105F): keep fast polling and recording under cook1
        client.state = _state(on=False, fan=False, grill=105)
        await poller.poll_once(now=1008.0)
        assert poller.is_cooling() is True
        assert poller.is_idle() is False
        assert poller.current_interval() == 2.0
        assert len(storage.get_readings(cook_id=cook1_id)) == 5
        assert storage.get_cook(cook1_id)["endedAt"] == 1006.0

        # 4. Drops below 100F (99F) with fan off: enter idle backoff, stop DB writes and Wi-Fi scans
        scans_before = client.wifi_scans
        client.state = _state(on=False, fan=False, grill=99)
        await poller.poll_once(now=2000.0)
        assert poller.is_cooling() is False
        assert poller.is_idle() is True
        assert poller.current_interval() == 30.0
        assert poller.latest["sample"]["grill"] == 99
        assert len(storage.get_readings()) == 5
        assert client.wifi_scans == scans_before

        # 5. Grill turns back on: immediately snap back to 2s polling and open cook2
        client.state = _state(on=True, fan=True, grill=99)
        await poller.poll_once(now=2030.0)
        assert poller.is_idle() is False
        assert poller.current_interval() == 2.0
        assert poller.tracker.cook_id is not None and poller.tracker.cook_id != cook1_id
        assert len(storage.get_readings()) == 6
    finally:
        storage.close()


async def test_idle_backoff_celsius_threshold():
    client = ScriptedGrillClient()
    storage = Storage(":memory:")
    cfg = AppConfig(
        grill_host="192.168.86.50",
        model="PB850PS2",
        local_only=True,
        interval=2.0,
        idle_interval=30.0,
        idle_temp_f=100,
        wifi_scan_every=0,
        db_path=":memory:",
    )
    try:
        poller = GrillPoller(cfg, client, storage)
        client.state = _state(on=False, fan=False, grill=39, fahrenheit=False)
        await poller.poll_once(now=1000.0)
        assert poller.is_cooling() is True
        assert poller.is_idle() is False

        client.state = _state(on=False, fan=False, grill=37, fahrenheit=False)
        await poller.poll_once(now=1002.0)
        assert poller.is_cooling() is False
        assert poller.is_idle() is True
        assert poller.current_interval() == 30.0
    finally:
        storage.close()


# Lost contact, cook summary and the health check

ON = _state(on=True, fan=True, grill=225)
OFF = _state(on=False, fan=True, grill=150)


class UnreachableGrill(ScriptedGrillClient):
    """Answers with ``state``, or fails like a grill that is off the network when it is None."""

    async def get_state(self):
        if self.state is None:
            raise ConnectionError("no answer")
        return dict(self.state)


def _poller(storage: Storage, **cfg) -> tuple[GrillPoller, UnreachableGrill]:
    client = UnreachableGrill()
    config = AppConfig(grill_host="grill.test", local_only=True, wifi_scan_every=0, db_path=":memory:", **cfg)
    return GrillPoller(config, client, storage), client


async def _poll(poller, client, state, times):
    client.state = state
    for t in times:
        await poller._tick(float(t))


def _alerts(storage: Storage) -> list[tuple[str, str]]:
    return [(a["alertKey"], a["message"]) for a in reversed(storage.list_alerts())]


def _contact_alerts(storage: Storage) -> list[str]:
    return [k for k, _ in _alerts(storage) if "contact" in k]


async def test_lost_contact_and_recovery_during_a_cook():
    storage = Storage(":memory:")
    try:
        poller, client = _poller(storage)
        await _poll(poller, client, ON, range(1000, 1010, 2))
        await _poll(poller, client, None, range(1010, 1308, 10))
        assert _contact_alerts(storage) == []  # under 5 minutes

        await _poll(poller, client, None, range(1308, 1500, 10))
        assert _contact_alerts(storage) == ["lost_contact:1008"]
        lost = dict(_alerts(storage))["lost_contact:1008"]
        assert "no reading for 5m 00s" in lost and "225°F" in lost

        await _poll(poller, client, ON, range(1608, 1620, 2))
        assert _contact_alerts(storage) == ["lost_contact:1008", "contact_restored:1008"]
        restored = dict(_alerts(storage))["contact_restored:1008"]
        assert "restored after 10m 00s" in restored and "It is on" in restored

        # A second loss in the same cook is reported again.
        await _poll(poller, client, None, range(1620, 2000, 10))
        assert _contact_alerts(storage)[-1] == "lost_contact:1618"
    finally:
        storage.close()


async def test_empty_replies_count_as_lost_contact():
    storage = Storage(":memory:")
    try:
        poller, client = _poller(storage)
        await _poll(poller, client, ON, [1000])

        async def blank():
            return None

        client.get_state = blank
        await _poll(poller, client, ON, range(1002, 1400, 10))
        assert _contact_alerts(storage) == ["lost_contact:1000"]
    finally:
        storage.close()


async def test_no_lost_contact_alert_without_an_open_cook_or_when_switched_off():
    storage = Storage(":memory:")
    try:
        poller, client = _poller(storage)
        await _poll(poller, client, None, range(0, 900, 30))
        await _poll(poller, client, ON, [1000])
        await _poll(poller, client, OFF, [1002, 1004, 1006, 1008])
        await _poll(poller, client, None, range(1010, 3000, 30))
        assert _contact_alerts(storage) == []

        poller.settings.update({"alertConfig": {"lostContact": False}})
        await _poll(poller, client, ON, [3000])
        await _poll(poller, client, None, range(3002, 4000, 30))
        assert _contact_alerts(storage) == []
    finally:
        storage.close()


async def test_lost_contact_across_app_restarts():
    storage = Storage(":memory:")
    try:
        poller, client = _poller(storage)
        await _poll(poller, client, ON, [1000])

        # Restarted 10 minutes later with the grill gone: wait 5 minutes of our own first.
        poller, client = _poller(storage)
        await _poll(poller, client, None, range(1600, 1890, 10))
        assert _contact_alerts(storage) == []
        await _poll(poller, client, None, [1900])
        assert _contact_alerts(storage) == ["lost_contact:1000"]

        # Restarted again: not reported twice, but the recovery still is.
        poller, client = _poller(storage)
        await _poll(poller, client, None, range(2000, 2700, 30))
        await _poll(poller, client, ON, [2700])
        assert _contact_alerts(storage) == ["lost_contact:1000", "contact_restored:1000"]
    finally:
        storage.close()


async def test_cook_left_open_days_ago_is_not_reported_as_lost():
    storage = Storage(":memory:")
    try:
        poller, client = _poller(storage)
        await _poll(poller, client, ON, [1000])
        poller, client = _poller(storage)
        await _poll(poller, client, None, range(260000, 262000, 30))
        assert _contact_alerts(storage) == []
    finally:
        storage.close()


async def test_cook_summary_has_real_numbers():
    storage = Storage(":memory:")
    try:
        poller, client = _poller(storage)
        await _poll(poller, client, ON, range(1000, 4600, 2))
        # One stray off reading does not end the cook or send the summary.
        await _poll(poller, client, OFF, [4600])
        await _poll(poller, client, ON, [4602])
        assert "cook_done" not in dict(_alerts(storage))

        await _poll(poller, client, OFF, range(4604, 4630, 2))
        done = [m for k, m in _alerts(storage) if k == "cook_done"]
        # 1 h of auger time at the default 4 lb per hour.
        assert done == ["Cook complete (duration: 1h 00m, peak: 225°F, pellets: ~4.0 lb)."]
    finally:
        storage.close()


async def test_poll_loop_health(monkeypatch):
    storage = Storage(":memory:")
    try:
        poller, client = _poller(storage, interval=0.01)
        assert poller.is_running() is False
        client.state = None
        poller.start()
        await asyncio.sleep(0.05)
        assert poller.link["fail"] > 0
        assert poller.is_running() is True  # an unreachable grill is not a stuck loop

        # A loop that has not come round for minutes is stuck.
        hung = time.monotonic() + 151
        monkeypatch.setattr("grill_live.poller.time.monotonic", lambda: hung)
        poller._stop_event.set()
        assert poller.is_running() is False
        await poller.stop()
    finally:
        storage.close()


async def test_cook_figures_do_not_depend_on_the_history_kept_in_memory():
    """A cook of any length keeps its start and totals, also across a restart."""
    storage = Storage(":memory:")
    try:
        poller, client = _poller(storage)
        await _poll(poller, client, _state(on=True, fan=True, grill=100), [1000])
        await _poll(poller, client, _state(on=True, fan=True, grill=300), [1010])
        await _poll(poller, client, _state(on=True, fan=True, grill=180), range(1020, 1000 + 20 * 3600, 10))
        now = 1000 + 20 * 3600.0
        assert len(poller.samples) <= 361

        restarted, _ = _poller(storage)
        for p in (poller, restarted):
            d = p.current_derived(now=now)
            assert d["cookSeconds"] == 72000
            assert d["readings"] == 7200
            assert d["augerOnSeconds"] == 71990
            assert d["pelletsCook"] == 79.99
            assert d["peak"] == 300
            assert d["preheatSeconds"] == 10
            assert d["inZone"] == 100
    finally:
        storage.close()
