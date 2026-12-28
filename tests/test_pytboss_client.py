"""Unit tests for PytbossGrillClient using captured PB850PS2 (PBL) frames."""

import pytest

from grill_live.grill.pytboss_client import PytbossGrillClient

# Real frames captured from a real PB850PS2 (app: Lowes). ID and Wi-Fi name are made up.
PBL_LOWES_STATE = {
    "sc_12": "FE0C00050009060009060000000000000000080201080000080201FF",
    "sc_11": "FE0B000500090600090600000000000000000806000806020100000000000000000001010100000100000000FF",
}


class FakeConn:
    def __init__(self, state_resp):
        self.state_resp = state_resp
        self.calls = []
        self.connected = False

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    def set_state_callback(self, cb):
        self._state_cb = cb

    def set_vdata_callback(self, cb):
        self._vdata_cb = cb

    async def send_command(self, method, params):
        self.calls.append((method, params))
        if method == "PB.GetState":
            return self.state_resp
        if method == "Sys.GetInfo":
            return {
                "id": "PBL-000000000000",
                "app": "Lowes",
                "fw_id": "20200719-061935",
                "mg_version": "2.17.0",
                "uptime": 120,
                "ram_free": 59560,
                "ram_min_free": 37624,
                "ram_size": 232224,
                "arch": "esp32",
                "wifi": {"ssid": "Example WiFi"},
            }
        if method == "PB.GetFirmwareVersion":
            return {"firmwareVersion": "0.5.7"}
        return None


async def test_pb850ps2_capabilities_and_real_frame_decode():
    conn = FakeConn(PBL_LOWES_STATE)
    client = PytbossGrillClient("192.168.86.50", model="PB850PS2", conn=conn)
    await client.start()

    caps = client.capabilities(fahrenheit=True)
    assert caps.model == "PB850PS2"
    assert caps.board == "PBL"
    assert caps.meat_probes == 2
    assert caps.native_probe_targets == [1]
    assert caps.has_lights is False
    assert caps.has_prime is True
    assert caps.has_power_off is True
    assert caps.has_remote_power_on is False
    assert 180 in caps.temp_increments and 500 in caps.temp_increments and 227 not in caps.temp_increments

    st = await client.get_state()
    assert st is not None
    assert st["on"] is True
    assert st["set"] == 180
    assert st["grill"] == 82
    assert st["p1"] is None
    assert st["p2"] is None
    assert st["p3"] is None
    assert st["p4"] is None
    assert st["p1Target"] == 50
    assert st["fan"] is True
    assert st["auger"] is True
    assert st["igniter"] is True
    assert st["light"] is False
    assert st["prime"] is False
    assert st["errors"] == []

    info = await client.get_info()
    assert info["board"] == "PBL"
    assert info["model"] == "PB850PS2"
    assert info["pbFirmware"] == "0.5.7"
    assert info["ssid"] == "Example WiFi"


async def test_empty_state_returns_none():
    conn = FakeConn({"sc_11": "", "sc_12": ""})
    client = PytbossGrillClient("192.168.86.50", model="PB850PS2", conn=conn)
    await client.start()
    assert await client.get_state() is None


async def test_control_validation_and_forwarding():
    conn = FakeConn(PBL_LOWES_STATE)
    client = PytbossGrillClient("192.168.86.50", model="PB850PS2", conn=conn)
    await client.start()
    await client.get_state()

    with pytest.raises(ValueError, match="Invalid temperature"):
        await client.set_grill_temperature(227)

    with pytest.raises(ValueError, match="does not have a controllable light"):
        await client.set_light(True)

    with pytest.raises(ValueError, match="supports 2 probes"):
        await client.set_probe_target(3, 165)

    assert await client.set_grill_temperature(250) == 250
    assert any(m == "PB.SendMCUCommand" for m, _ in conn.calls)

    await client.set_primer_motor(True)
    await client.set_primer_motor(False)
    await client.turn_grill_off()


async def test_partial_sc12_and_sc11_frames_do_not_zero_missing_fields():
    conn = FakeConn({"sc_11": "", "sc_12": PBL_LOWES_STATE["sc_12"]})
    client = PytbossGrillClient("192.168.86.50", model="PB850PS2", conn=conn)
    await client.start()

    st12 = await client.get_state()
    assert st12 is not None
    assert st12["set"] == 180
    assert st12["grill"] == 82
    assert "on" not in st12
    assert "fan" not in st12
    assert "auger" not in st12

    conn.state_resp = {"sc_11": PBL_LOWES_STATE["sc_11"], "sc_12": ""}
    st11 = await client.get_state()
    assert st11 is not None
    assert st11["on"] is True
    assert st11["fan"] is True
    assert "grill" not in st11
    assert "set" not in st11


async def test_poller_preserves_on_state_across_partial_sc12_frame():
    from grill_live.config import AppConfig
    from grill_live.controls import GrillControls
    from grill_live.poller import GrillPoller
    from grill_live.storage import Storage

    # sc_12 with grillSetTemp=190 (01 09 00) and grillTemp=082 (00 08 02)
    sc12_190 = "FE0C00050009060009060000000000000000080201090000080201FF"
    conn = FakeConn(PBL_LOWES_STATE)
    client = PytbossGrillClient("192.168.86.50", model="PB850PS2", conn=conn)
    await client.start()
    cfg = AppConfig(grill_host="192.168.86.50", model="PB850PS2", local_only=True, wifi_scan_every=0, db_path=":memory:")
    storage = Storage(":memory:")
    try:
        poller = GrillPoller(cfg, client, storage)
        await poller.poll_once(now=1000.0)
        assert poller.latest["sample"]["on"] is True
        assert poller.latest["sample"]["set"] == 180

        # Simulate post-command partial sc_12-only frame (sc_11 still blank)
        conn.state_resp = {"sc_11": "", "sc_12": sc12_190}
        await poller.poll_once(now=1002.0)
        assert poller.latest["sample"]["on"] is True
        assert poller.latest["sample"]["set"] == 190
        assert poller.latest["sample"]["fan"] is True

        # Follow-up write succeeds instead of falsely raising "grill is off"
        applied = await GrillControls(poller).set_grill_temp(180, actor="local")
        assert applied == 180
    finally:
        storage.close()


async def test_grill_unreachable_at_startup_connects_on_a_later_request():
    from pytboss.exceptions import NotConnectedError

    class SleepingConn(FakeConn):
        asleep = True

        async def connect(self):
            if self.asleep:
                raise NotConnectedError("no answer")
            await super().connect()

    conn = SleepingConn(PBL_LOWES_STATE)
    client = PytbossGrillClient("192.0.2.1", model="PB850PS2", conn=conn)
    await client.start()
    assert client.capabilities().board == "PBL"
    with pytest.raises(NotConnectedError):
        await client.get_info()
    conn.asleep = False
    assert (await client.get_info())["ssid"] == "Example WiFi"
    assert (await client.get_state())["on"] is True


async def test_unknown_model_still_stops_the_app():
    from pytboss.exceptions import InvalidGrill

    with pytest.raises(InvalidGrill):
        await PytbossGrillClient("192.0.2.1", model="NOPE", conn=FakeConn(PBL_LOWES_STATE)).start()
