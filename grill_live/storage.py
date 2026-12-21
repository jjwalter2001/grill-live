"""SQLite storage layer for cooks, readings, settings, command audit, and alert history."""

from __future__ import annotations

import csv
import json
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from grill_live.alerts import DEFAULT_ALERT_CONFIG

READING_BOOL_KEYS = ("on", "fan", "auger", "igniter", "light", "prime", "fahrenheit")
COOK_RESUME_GAP_SECONDS = 1800
OFF_SAMPLES_TO_CLOSE = 3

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
    UNIQUE(cook_id, alert_key)
);
"""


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


class Storage:
    def __init__(self, db_path: str = "data/grill_live.db") -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._active_cook_id: int | None = None
        self._last_closed_cook_id: int | None = None
        self._consecutive_off = 0
        self.init_db()

    def init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
            cur = self._conn.execute(
                "SELECT id FROM cooks WHERE ended_at IS NULL ORDER BY started_at DESC LIMIT 1"
            )
            row = cur.fetchone()
            self._active_cook_id = row["id"] if row else None

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @property
    def active_cook_id(self) -> int | None:
        with self._lock:
            return self._active_cook_id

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

    def _compute_cook_summary(self, cook_id: int, lb_per_auger_hour: float) -> tuple[float | None, float, float]:
        rows = self._conn.execute(
            "SELECT ts, grill, auger FROM readings WHERE cook_id = ? ORDER BY ts ASC",
            (cook_id,),
        ).fetchall()
        peak: float | None = None
        auger_sec = 0.0
        for i, r in enumerate(rows):
            if r["grill"] is not None:
                peak = r["grill"] if peak is None else max(peak, r["grill"])
            if i + 1 < len(rows) and r["auger"]:
                dt = rows[i + 1]["ts"] - r["ts"]
                if 0 < dt < 15:
                    auger_sec += dt
        pellets = auger_sec / 3600.0 * lb_per_auger_hour
        return peak, auger_sec, pellets

    def _close_cook(self, cook_id: int, ended_at: float, lb_per_auger_hour: float) -> None:
        peak, auger_sec, pellets = self._compute_cook_summary(cook_id, lb_per_auger_hour)
        self._conn.execute(
            "UPDATE cooks SET ended_at = ?, peak_temp = ?, auger_on_seconds = ?, pellets_lbs = ? WHERE id = ?",
            (ended_at, peak, auger_sec, pellets, cook_id),
        )
        self._conn.commit()

    def record_reading(
        self,
        row: dict[str, Any],
        model: str | None = None,
        board: str | None = None,
        lb_per_auger_hour: float = 4.0,
        cooling: bool = False,
    ) -> int | None:
        """Persist a reading and manage active cook open/resume/close transitions.

        When ``is_on`` is False and no cook is open:
        - If ``cooling`` is True, store the reading under ``_last_closed_cook_id``
          (or ``None`` if restarted mid-cooldown) so the cool-down curve is preserved
          without reopening the cook's ``ended_at``.
        - If ``cooling`` is False (cold idle), skip inserting the reading.
        """
        ts = float(row["t"])
        is_on = bool(row.get("on"))
        with self._lock:
            cook_id = self._active_cook_id
            if is_on:
                self._consecutive_off = 0
                self._last_closed_cook_id = None
                if cook_id is not None:
                    last_row = self._conn.execute(
                        "SELECT MAX(ts) AS last_ts FROM readings WHERE cook_id = ?",
                        (cook_id,),
                    ).fetchone()
                    last_ts = last_row["last_ts"] if last_row else None
                    if last_ts is not None and ts - last_ts > COOK_RESUME_GAP_SECONDS:
                        self._close_cook(cook_id, last_ts, lb_per_auger_hour)
                        cook_id = None
                if cook_id is None:
                    cur = self._conn.execute(
                        "INSERT INTO cooks(started_at, model, board, peak_temp) VALUES(?, ?, ?, ?)",
                        (ts, model, board, row.get("grill")),
                    )
                    cook_id = int(cur.lastrowid)
                    self._active_cook_id = cook_id
            else:
                if cook_id is not None:
                    self._consecutive_off += 1
                    if self._consecutive_off >= OFF_SAMPLES_TO_CLOSE:
                        self._insert_reading_row(cook_id, row)
                        self._close_cook(cook_id, ts, lb_per_auger_hour)
                        self._last_closed_cook_id = cook_id
                        self._active_cook_id = None
                        self._consecutive_off = 0
                        return cook_id
                elif cooling:
                    cook_id = self._last_closed_cook_id
                    self._insert_reading_row(cook_id, row)
                    self._conn.commit()
                    return cook_id
                else:
                    return None
            self._insert_reading_row(cook_id, row)
            if cook_id is not None and row.get("grill") is not None:
                self._conn.execute(
                    "UPDATE cooks SET peak_temp = MAX(COALESCE(peak_temp, ?), ?) WHERE id = ?",
                    (row["grill"], row["grill"], cook_id),
                )
            self._conn.commit()
            return cook_id

    def _insert_reading_row(self, cook_id: int | None, row: dict[str, Any]) -> None:
        self._conn.execute(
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

    def get_readings(
        self,
        cook_id: int | None = None,
        since: float = 0.0,
        limit: int = 30000,
    ) -> list[dict[str, Any]]:
        with self._lock:
            clauses = ["ts > ?"]
            params: list[Any] = [since]
            if cook_id is not None:
                clauses.append("cook_id = ?")
                params.append(cook_id)
            where = " AND ".join(clauses)
            rows = self._conn.execute(
                f"SELECT * FROM readings WHERE {where} ORDER BY ts ASC LIMIT ?",
                (*params, limit),
            ).fetchall()
            return [_row_to_reading(r) for r in rows]

    def get_recent_readings(self, max_rows: int = 30000) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM (SELECT * FROM readings ORDER BY ts DESC LIMIT ?) ORDER BY ts ASC",
                (max_rows,),
            ).fetchall()
            return [_row_to_reading(r) for r in rows]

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

    def record_alert(self, cook_id: int | None, alert_key: str, message: str, ts: float | None = None) -> bool:
        """Record an alert in alert_log. Returns True if newly inserted, False if duplicate."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO alert_log(cook_id, ts, alert_key, message) VALUES(?, ?, ?, ?)",
                (cook_id, ts if ts is not None else time.time(), alert_key, message),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_alerts(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM alert_log ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "cookId": r["cook_id"],
                    "ts": r["ts"],
                    "alertKey": r["alert_key"],
                    "message": r["message"],
                }
                for r in rows
            ]

    def import_legacy_csv(self, csv_path: str | Path, model: str | None = None, board: str | None = None) -> int:
        """Import rows from a legacy grill-live daily CSV file into SQLite."""
        path = Path(csv_path)
        if not path.exists():
            return 0
        count = 0
        with path.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                try:
                    t = float(r["t"])
                except (KeyError, ValueError):
                    continue
                row: dict[str, Any] = {"t": t, "fahrenheit": True}
                for k in ("on", "fan", "auger", "igniter", "light", "prime"):
                    row[k] = r.get(k, "") == "1"
                for k in ("grill", "set", "p1", "p2", "p3", "p4", "smoker", "p1Target", "p2Target"):
                    v = r.get(k, "")
                    row[k] = int(v) if v not in ("", None) else None
                errs = r.get("errors", "")
                row["errors"] = [e for e in errs.split("|") if e]
                self.record_reading(row, model=model, board=board)
                count += 1
        return count


def legacy_log_name(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d") + ".csv"
