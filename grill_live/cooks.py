"""The cook tracker: the one place that decides when a cook starts and ends."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

from grill_live.analytics import CookTotals
from grill_live.storage import Storage

logger = logging.getLogger(__name__)

COOK_RESUME_GAP_SECONDS = 1800
OFF_SAMPLES_TO_CLOSE = 3


@dataclass(frozen=True)
class CookOpened:
    cook_id: int


@dataclass(frozen=True)
class CookClosed:
    """``off``: the grill was switched off. ``gap``: readings stopped for too long to be the same cook."""

    cook_id: int
    reason: Literal["off", "gap"]


@dataclass(frozen=True)
class Tracked:
    """What happened to one reading: whether it was stored, under which cook, and what that changed."""

    recorded: bool
    cook_id: int | None = None
    events: tuple[CookOpened | CookClosed, ...] = ()


class CookTracker:
    """Files readings under cooks and keeps the running totals of the open one.

    A cook left open by a previous run of the app is picked up again, totals included.
    """

    def __init__(self, storage: Storage) -> None:
        self._storage = storage
        self._last_closed_id: int | None = None
        self._load()

    def _load(self) -> None:
        """Take the open cook, if any, from the database."""
        self._off_count = 0
        self.cook_id: int | None = None
        self.totals: CookTotals | None = None
        open_cook = self._storage.get_open_cook()
        if open_cook is not None:
            self.cook_id = open_cook["id"]
            self.totals = CookTotals(open_cook["startedAt"])
            for row in self._storage.get_readings(cook_id=self.cook_id, limit=None):
                self.totals.add(row)

    def record(
        self,
        row: dict[str, Any],
        model: str | None = None,
        board: str | None = None,
        lb_per_auger_hour: float = 4.0,
        cooling: bool = False,
    ) -> Tracked:
        """Store a reading, opening or closing a cook as needed.

        - After a gap of COOK_RESUME_GAP_SECONDS the open cook ends at its last reading,
          whether the grill is on or off by then.
        - On: belongs to the open cook, or opens one.
        - Off with a cook open: still that cook, until OFF_SAMPLES_TO_CLOSE in a row end it.
        - Off without a cook: while ``cooling``, stored under the cook that just ended (or
          none after a restart) to keep the cool-down curve. Otherwise not stored.
        """
        try:
            with self._storage.transaction():
                stale = self._close_after_gap(row["t"], lb_per_auger_hour)
                if row.get("on"):
                    return self._record_on(row, model, board, stale)
                if self.cook_id is not None:
                    return self._record_off(row, lb_per_auger_hour)
                if cooling:
                    self._storage.insert_reading(self._last_closed_id, row)
                    return Tracked(True, self._last_closed_id, stale)
                return Tracked(False, events=stale)
        except Exception:
            self._load()  # the write was rolled back, so go back to what is stored
            raise

    def _close_after_gap(self, now: float, lb_per_auger_hour: float) -> tuple[CookClosed, ...]:
        last_at = self.totals.last_at if self.totals is not None else None
        if last_at is None or now - last_at <= COOK_RESUME_GAP_SECONDS:
            return ()
        return (self._close(last_at, "gap", lb_per_auger_hour),)

    def _record_on(
        self, row: dict[str, Any], model: str | None, board: str | None, stale: tuple[CookClosed, ...]
    ) -> Tracked:
        events: list[CookOpened | CookClosed] = [*stale]
        self._off_count = 0
        self._last_closed_id = None
        if self.cook_id is None:
            self.cook_id = self._storage.open_cook(row["t"], model, board, row.get("grill"))
            self.totals = CookTotals(row["t"])
            events.append(CookOpened(self.cook_id))
            logger.info("Cook %d started", self.cook_id)
        self._add(row)
        return Tracked(True, self.cook_id, tuple(events))

    def _record_off(self, row: dict[str, Any], lb_per_auger_hour: float) -> Tracked:
        cook_id = self.cook_id
        self._add(row)
        self._off_count += 1
        if self._off_count < OFF_SAMPLES_TO_CLOSE:
            return Tracked(True, cook_id)
        closed = self._close(row["t"], "off", lb_per_auger_hour)
        self._last_closed_id = cook_id
        return Tracked(True, cook_id, (closed,))

    def _add(self, row: dict[str, Any]) -> None:
        if not self._storage.insert_reading(self.cook_id, row):
            return  # a reading with this timestamp is already stored
        peak = self.totals.peak
        self.totals.add(row)
        if self.totals.peak != peak:
            self._storage.set_cook_peak(self.cook_id, self.totals.peak)

    def _close(self, ended_at: float, reason: Literal["off", "gap"], lb_per_auger_hour: float) -> CookClosed:
        cook_id, totals = self.cook_id, self.totals
        self._storage.close_cook(
            cook_id,
            ended_at,
            totals.peak,
            totals.auger_seconds,
            totals.auger_seconds / 3600.0 * lb_per_auger_hour,
        )
        self.cook_id = self.totals = None
        self._off_count = 0
        logger.info("Cook %d ended (%s)", cook_id, reason)
        return CookClosed(cook_id, reason)
