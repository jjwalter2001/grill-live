"""The primer stops by itself."""

import asyncio

import pytest
from test_poller import ScriptedGrillClient

from grill_live import controls as controls_module
from grill_live.config import AppConfig
from grill_live.controls import GrillControls
from grill_live.poller import GrillPoller
from grill_live.storage import Storage


class PrimerClient(ScriptedGrillClient):
    def __init__(self, failures: int = 0) -> None:
        super().__init__()
        self.primer: list[bool] = []
        self.failures = failures

    async def set_primer_motor(self, on: bool) -> None:
        if not on and self.failures:
            self.failures -= 1
            raise ConnectionError("no answer")
        self.primer.append(on)


@pytest.fixture
def make_controls(monkeypatch):
    monkeypatch.setattr(controls_module, "PRIME_MAX_SECONDS", 0.05)
    monkeypatch.setattr(controls_module, "PRIME_STOP_RETRY_SECONDS", 0.01)
    storage = Storage(":memory:")

    def make(client):
        return GrillControls(GrillPoller(AppConfig(grill_host="grill", db_path=":memory:"), client, storage))

    yield make
    storage.close()


async def test_primer_stops_by_itself_even_after_failed_attempts(make_controls):
    client = PrimerClient(failures=2)
    await make_controls(client).set_prime(True, "me")
    assert client.primer == [True]
    await asyncio.sleep(0.2)
    assert client.primer == [True, False]


async def test_pressing_stop_cancels_the_automatic_stop(make_controls):
    client = PrimerClient()
    controls = make_controls(client)
    await controls.set_prime(True, "me")
    await controls.set_prime(False, "me")
    await asyncio.sleep(0.1)
    assert client.primer == [True, False]


async def test_shutdown_stops_a_running_primer(make_controls):
    client = PrimerClient()
    controls = make_controls(client)
    await controls.stop()
    assert client.primer == []
    await controls.set_prime(True, "me")
    await controls.stop()
    assert client.primer == [True, False]
