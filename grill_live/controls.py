"""Commands to the grill. Each one goes out under the shared RPC lock and into the audit log."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from grill_live.poller import GrillPoller

logger = logging.getLogger(__name__)

# The primer feeds pellets until it is told to stop, so a phone that drops off must not leave it running.
PRIME_MAX_SECONDS = 60.0
PRIME_STOP_RETRY_SECONDS = 5.0


class GrillControls:
    def __init__(self, poller: GrillPoller) -> None:
        self._poller = poller
        self._client = poller.client
        self._storage = poller.storage
        self._settings = poller.settings
        self._prime_stop: asyncio.Task[None] | None = None

    async def _send(
        self, actor: str, command: str, payload: dict[str, Any], call: Callable[[], Awaitable[Any]]
    ) -> Any:
        async with self._poller.rpc_lock:
            try:
                result = await call()
            except Exception as exc:
                self._storage.log_command(actor, command, payload, False, str(exc))
                raise
            self._storage.log_command(actor, command, payload, True)
            return result

    async def set_grill_temp(self, temp: int, actor: str) -> int:
        if not self._poller.grill_is_on:
            self._storage.log_command(actor, "set_grill_temp", {"temp": temp}, False, "grill is off")
            raise ValueError("Cannot change grill temperature while the grill is off")
        applied = await self._send(
            actor, "set_grill_temp", {"temp": temp}, lambda: self._client.set_grill_temperature(temp)
        )
        self._poller.refresh_probe_targets_soon()
        return applied

    async def set_probe_target(self, probe: int, temp: int | None, actor: str) -> dict[str, Any]:
        caps = self._client.capabilities(fahrenheit=self._poller.fahrenheit)
        if probe < 1 or probe > caps.meat_probes:
            raise ValueError(f"Invalid probe {probe}; {caps.model} supports {caps.meat_probes} probes")
        key = f"p{probe}"
        native = probe in caps.native_probe_targets
        if temp is None:
            self._settings.set_software_target(key, None)
            self._poller.probe_targets.pop(probe, None)
            self._storage.log_command(actor, "clear_probe_target", {"probe": probe}, True)
            return {"probe": probe, "temp": None, "native": native}

        written_to_grill = self._poller.grill_is_on
        if written_to_grill:
            await self._send(
                actor,
                "set_probe_target",
                {"probe": probe, "temp": temp, "native": native},
                lambda: self._client.set_probe_target(probe, temp),
            )
            self._poller.probe_targets[probe] = temp
        else:
            # Store app-side target even while off so alerts trigger once cooking starts.
            self._storage.log_command(
                actor, "set_probe_target_local", {"probe": probe, "temp": temp, "native": False}, True
            )
        self._settings.set_software_target(key, temp)
        return {"probe": probe, "temp": int(temp), "native": native, "writtenToGrill": written_to_grill}

    async def power_off(self, actor: str) -> None:
        await self._send(actor, "power_off", {}, self._client.turn_grill_off)

    async def set_prime(self, on: bool, actor: str) -> None:
        """Run or stop the primer. It stops by itself after PRIME_MAX_SECONDS; starting it again restarts the time."""
        if on:
            # Armed first: if the start request times out, the motor may be running all the same.
            self._cancel_prime_stop()
            self._prime_stop = asyncio.create_task(self._stop_prime_later(), name="prime-stop")
        await self._send(actor, "set_prime", {"on": on}, lambda: self._client.set_primer_motor(on))
        if not on:
            self._cancel_prime_stop()

    def _cancel_prime_stop(self) -> None:
        if self._prime_stop is not None:
            self._prime_stop.cancel()
            self._prime_stop = None

    async def _stop_prime_later(self) -> None:
        await asyncio.sleep(PRIME_MAX_SECONDS)
        while True:
            try:
                await self._send("auto-stop", "set_prime", {"on": False}, lambda: self._client.set_primer_motor(False))
                return
            except Exception as exc:
                logger.warning("Could not stop the primer, trying again: %s", exc)
                await asyncio.sleep(PRIME_STOP_RETRY_SECONDS)

    async def stop(self) -> None:
        """Called on shutdown. Stops a primer that is still running, because nothing would stop it afterwards."""
        if self._prime_stop is None or self._prime_stop.done():
            return
        self._cancel_prime_stop()
        try:
            await self._send("shutdown", "set_prime", {"on": False}, lambda: self._client.set_primer_motor(False))
        except Exception as exc:
            logger.error("Could not stop the primer at shutdown: %s", exc)

    async def set_light(self, on: bool, actor: str) -> None:
        await self._send(actor, "set_light", {"on": on}, lambda: self._client.set_light(on))
