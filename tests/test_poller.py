"""Unit tests for GrillPoller cool-down-aware idle backoff."""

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
        cook1_id = storage.active_cook_id
        assert cook1_id is not None
        assert poller.is_idle() is False
        assert poller.is_cooling() is False
        assert poller.current_interval() == 2.0
        assert len(storage.get_readings()) == 1

        # 2. Three off polls while cooling (fan on, 150F) close cook1 but keep recording
        client.state = _state(on=False, fan=True, grill=150)
        for i in range(3):
            await poller.poll_once(now=1002.0 + i * 2)
        assert storage.active_cook_id is None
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
        assert storage.active_cook_id is not None and storage.active_cook_id != cook1_id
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
