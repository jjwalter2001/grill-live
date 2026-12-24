"""SQLite storage layer for cooks, readings, settings, command audit, and alert history."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from grill_live.alerts import DEFAULT_ALERT_CONFIG

READING_BOOL_KEYS = ("on", "fan", "auger", "igniter", "light", "prime", "fahrenheit")
MAX_READINGS = 30000

DEFAULT_SETTINGS: dict[str, Any] = {
    "lbPerAugerHour": 4.0,
    "augerTotal": 0.0,
    "hopper": None,
    "apNames": {},
    "softwareTargets": {},
    "alertConfig": dict(DEFAULT_ALERT_CONFIG),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cooks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at REAL NOT NULL,
    ended_at REAL,
    name TEXT,
    notes TEXT,
    model TEXT,
    board TEXT,
    peak_temp REAL,
    auger_on_seconds REAL DEFAULT 0,
    pellets_lbs REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cook_id INTEGER REFERENCES cooks(id),
    ts REAL NOT NULL UNIQUE,
    on_state INTEGER,
    grill INTEGER,
    set_temp INTEGER,
    p1 INTEGER,
    p2 INTEGER,
    p3 INTEGER,
    p4 INTEGER,
    smoker INTEGER,
    p1_target INTEGER,
    p2_target INTEGER,
    fan INTEGER,
    auger INTEGER,
    igniter INTEGER,
    light INTEGER,
    prime INTEGER,
    fahrenheit INTEGER DEFAULT 1,
    errors_json TEXT DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_readings_cook_ts ON readings(cook_id, ts);

CREATE TABLE IF NOT EXISTS kv_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS command_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT,
    command TEXT NOT NULL,
    payload_json TEXT,
    ok INTEGER NOT NULL,
    error TEXT
);

CREATE TABLE IF NOT EXISTS alert_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cook_id INTEGER,
    ts REAL NOT NULL,
    alert_key TEXT NOT NULL,
    message TEXT NOT NULL,
    delivery TEXT NOT NULL DEFAULT 'sent',
    UNIQUE(cook_id, alert_key)
);
"""

SCHEMA_VERSION = 1


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring a database from an earlier release up to SCHEMA_VERSION (PRAGMA user_version)."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        return
    # 1 (0.3.0): delivery state of each alert. Alerts recorded by earlier releases count as
    # sent, so an upgrade does not send them again.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(alert_log)")}
    if "delivery" not in columns:
        conn.execute("ALTER TABLE alert_log ADD COLUMN delivery TEXT NOT NULL DEFAULT 'sent'")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _row_to_reading(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "t": row["ts"],
        "cookId": row["cook_id"],
        "on": bool(row["on_state"]) if row["on_state"] is not None else False,
        "grill": row["grill"],
        "set": row["set_temp"],
        "p1": row["p1"],
        "p2": row["p2"],
        "p3": row["p3"],
        "p4": row["p4"],
        "smoker": row["smoker"],
        "p1Target": row["p1_target"],
        "p2Target": row["p2_target"],
        "fan": bool(row["fan"]) if row["fan"] is not None else False,
        "auger": bool(row["auger"]) if row["auger"] is not None else False,
        "igniter": bool(row["igniter"]) if row["igniter"] is not None else False,
        "light": bool(row["light"]) if row["light"] is not None else False,
        "prime": bool(row["prime"]) if row["prime"] is not None else False,
        "fahrenheit": bool(row["fahrenheit"]) if row["fahrenheit"] is not None else True,
        "errors": json.loads(row["errors_json"] or "[]"),
    }


def _row_to_cook(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "startedAt": row["started_at"],
        "endedAt": row["ended_at"],
        "name": row["name"],
        "notes": row["notes"],
        "model": row["model"],
        "board": row["board"],
        "peakTemp": row["peak_temp"],
        "augerOnSeconds": round(row["auger_on_seconds"] or 0.0, 1),
        "pelletsLbs": round(row["pellets_lbs"] or 0.0, 2),
        "readingCount": row["reading_count"] if "reading_count" in row.keys() else None,
    }


def _row_to_alert(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "cookId": row["cook_id"],
        "ts": row["ts"],
        "alertKey": row["alert_key"],
        "message": row["message"],
        "delivery": row["delivery"],
    }


class Storage:
    def __init__(self, db_path: str = "data/grill_live.db") -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.init_db()

    def init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)
            _migrate(self._conn)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            out = {
                "lbPerAugerHour": DEFAULT_SETTINGS["lbPerAugerHour"],
                "augerTotal": DEFAULT_SETTINGS["augerTotal"],
                "hopper": DEFAULT_SETTINGS["hopper"],
                "apNames": dict(DEFAULT_SETTINGS["apNames"]),
                "softwareTargets": dict(DEFAULT_SETTINGS["softwareTargets"]),
                "alertConfig": dict(DEFAULT_ALERT_CONFIG),
            }
            for row in self._conn.execute("SELECT key, value_json FROM kv_settings"):
                try:
                    val = json.loads(row["value_json"])
                except ValueError:
                    continue
                if row["key"] == "alertConfig" and isinstance(val, dict):
                    merged = dict(DEFAULT_ALERT_CONFIG)
                    merged.update(val)
                    out["alertConfig"] = merged
                else:
                    out[row["key"]] = val
            return out

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv_settings(key, value_json) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
                (key, json.dumps(value)),
            )
            self._conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Commit several writes as one. Can be nested; only the outermost block commits."""
        with self._lock:
            if self._conn.in_transaction:
                yield
                return
            self._conn.execute("BEGIN")
            with self._conn:
                yield

    def get_open_cook(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cooks WHERE ended_at IS NULL ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            return _row_to_cook(row) if row else None

    def open_cook(self, started_at: float, model: str | None, board: str | None, peak: float | None) -> int:
        with self.transaction():
            cur = self._conn.execute(
                "INSERT INTO cooks(started_at, model, board, peak_temp) VALUES(?, ?, ?, ?)",
                (started_at, model, board, peak),
            )
            return int(cur.lastrowid)

    def set_cook_peak(self, cook_id: int, peak: float) -> None:
        with self.transaction():
            self._conn.execute("UPDATE cooks SET peak_temp = ? WHERE id = ?", (peak, cook_id))

    def close_cook(
        self, cook_id: int, ended_at: float, peak: float | None, auger_seconds: float, pellets_lbs: float
    ) -> None:
        with self.transaction():
            self._conn.execute(
                "UPDATE cooks SET ended_at = ?, peak_temp = ?, auger_on_seconds = ?, pellets_lbs = ? WHERE id = ?",
                (ended_at, peak, auger_seconds, pellets_lbs, cook_id),
            )

    def insert_reading(self, cook_id: int | None, row: dict[str, Any]) -> bool:
        """Store a reading. Returns False if one with the same timestamp exists."""
        with self.transaction():
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO readings(
                    cook_id, ts, on_state, grill, set_temp,
                    p1, p2, p3, p4, smoker, p1_target, p2_target,
                    fan, auger, igniter, light, prime, fahrenheit, errors_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cook_id,
                    round(float(row["t"]), 1),
                    int(bool(row.get("on"))),
                    row.get("grill"),
                    row.get("set"),
                    row.get("p1"),
                    row.get("p2"),
                    row.get("p3"),
                    row.get("p4"),
                    row.get("smoker"),
                    row.get("p1Target"),
                    row.get("p2Target"),
                    int(bool(row.get("fan"))),
                    int(bool(row.get("auger"))),
                    int(bool(row.get("igniter"))),
                    int(bool(row.get("light"))),
                    int(bool(row.get("prime"))),
                    int(bool(row.get("fahrenheit", True))),
                    json.dumps(row.get("errors") or []),
                ),
            )
            return cur.rowcount > 0

    def get_readings(
        self,
        cook_id: int | None = None,
        since: float = 0.0,
        limit: int | None = MAX_READINGS,
        until: float | None = None,
    ) -> list[dict[str, Any]]:
        """Readings after ``since`` and before ``until``, oldest first. Page with ``since`` when ``limit`` is reached."""
        with self._lock:
            clauses = ["ts > ?"]
            params: list[Any] = [since]
            if until is not None:
                clauses.append("ts < ?")
                params.append(until)
            if cook_id is not None:
                clauses.append("cook_id = ?")
                params.append(cook_id)
            where = " AND ".join(clauses)
            rows = self._conn.execute(
                f"SELECT * FROM readings WHERE {where} ORDER BY ts ASC LIMIT ?",
                (*params, -1 if limit is None else limit),
            ).fetchall()
            return [_row_to_reading(r) for r in rows]

    def get_recent_readings(self, seconds: float) -> list[dict[str, Any]]:
        """The last stored reading and those up to ``seconds`` before it, oldest first."""
        with self._lock:
            last = self._conn.execute("SELECT MAX(ts) FROM readings").fetchone()[0]
            return self.get_readings(since=last - seconds) if last is not None else []

    def list_cooks(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.*, COUNT(r.id) AS reading_count
                FROM cooks c
                LEFT JOIN readings r ON r.cook_id = c.id
                GROUP BY c.id
                ORDER BY c.started_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [_row_to_cook(r) for r in rows]

    def get_cook(self, cook_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT c.*, COUNT(r.id) AS reading_count
                FROM cooks c
                LEFT JOIN readings r ON r.cook_id = c.id
                WHERE c.id = ?
                GROUP BY c.id
                """,
                (cook_id,),
            ).fetchone()
            return _row_to_cook(row) if row else None

    def update_cook(self, cook_id: int, name: str | None = None, notes: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute("SELECT id FROM cooks WHERE id = ?", (cook_id,)).fetchone()
            if not cur:
                return None
            if name is not None:
                self._conn.execute("UPDATE cooks SET name = ? WHERE id = ?", (name.strip()[:120] or None, cook_id))
            if notes is not None:
                self._conn.execute("UPDATE cooks SET notes = ? WHERE id = ?", (notes.strip()[:2000] or None, cook_id))
            self._conn.commit()
            return self.get_cook(cook_id)

    def log_command(
        self,
        actor: str,
        command: str,
        payload: dict[str, Any] | None,
        ok: bool,
        error: str | None = None,
        ts: float | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO command_audit(ts, actor, command, payload_json, ok, error) VALUES(?, ?, ?, ?, ?, ?)",
                (ts if ts is not None else time.time(), actor, command, json.dumps(payload or {}), int(ok), error),
            )
            self._conn.commit()

    def list_command_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM command_audit ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "actor": r["actor"],
                    "command": r["command"],
                    "payload": json.loads(r["payload_json"] or "{}"),
                    "ok": bool(r["ok"]),
                    "error": r["error"],
                }
                for r in rows
            ]

    def get_sent_alert_keys(self, cook_id: int | None) -> set[str]:
        with self._lock:
            if cook_id is None:
                rows = self._conn.execute("SELECT alert_key FROM alert_log WHERE cook_id IS NULL").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT alert_key FROM alert_log WHERE cook_id = ?",
                    (cook_id,),
                ).fetchall()
            return {r["alert_key"] for r in rows}

    def record_alert(
        self,
        cook_id: int | None,
        alert_key: str,
        message: str,
        ts: float | None = None,
        delivery: str = "pending",
    ) -> bool:
        """Record an alert in alert_log. Returns True if newly inserted, False if duplicate.

        ``delivery`` is one of pending, sent, failed (refused), expired or skipped (Telegram not set up).
        """
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO alert_log(cook_id, ts, alert_key, message, delivery) VALUES(?, ?, ?, ?, ?)",
                (cook_id, ts if ts is not None else time.time(), alert_key, message, delivery),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def pending_alerts(self) -> list[dict[str, Any]]:
        """Alerts still waiting to be delivered, oldest first."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM alert_log WHERE delivery = 'pending' ORDER BY ts, id").fetchall()
            return [_row_to_alert(r) for r in rows]

    def set_alert_delivery(self, alert_id: int, delivery: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE alert_log SET delivery = ? WHERE id = ?", (delivery, alert_id))
            self._conn.commit()

    def list_alerts(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM alert_log ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [_row_to_alert(r) for r in rows]
