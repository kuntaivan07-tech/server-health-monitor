"""SQLite persistence (WAL) and alert state machine with anti-flapping & recovery tracking."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
import time
from typing import Optional

from .config import AlertPolicy

SCHEMA = """
CREATE TABLE IF NOT EXISTS check_state (
    check_key       TEXT PRIMARY KEY,
    label           TEXT    NOT NULL,
    consecutive_err INTEGER NOT NULL DEFAULT 0,
    is_alerting     INTEGER NOT NULL DEFAULT 0,
    opened_at       REAL,
    last_alert_at   REAL,
    last_status_ok  INTEGER NOT NULL DEFAULT 1,
    last_detail     TEXT    NOT NULL DEFAULT '',
    updated_at      REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS check_samples (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    check_key  TEXT    NOT NULL,
    ok         INTEGER NOT NULL,
    ts         REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_samples_key_ts ON check_samples(check_key, ts);

CREATE TABLE IF NOT EXISTS incidents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    check_key   TEXT    NOT NULL,
    label       TEXT    NOT NULL,
    event_type  TEXT    NOT NULL, -- 'ALERT' | 'RESOLVED'
    detail      TEXT    NOT NULL,
    downtime_s  REAL,
    ts          REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_incidents_ts ON incidents(ts DESC);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


@dataclass(slots=True)
class AlertTransition:
    event_type: str               # "ALERT" | "REPEAT" | "RESOLVED"
    check_key: str
    label: str
    detail: str
    downtime_seconds: Optional[float] = None


@dataclass(slots=True)
class IncidentRecord:
    check_key: str
    label: str
    event_type: str
    detail: str
    downtime_seconds: Optional[float]
    ts: float


@dataclass(slots=True)
class UptimeSummary:
    check_key: str
    label: str
    ok_samples: int
    total_samples: int
    current_ok: bool

    @property
    def percent(self) -> float:
        if self.total_samples == 0:
            return 100.0
        return (self.ok_samples / self.total_samples) * 100.0


class MonitorStore:
    """Thread-safe SQLite store managing check state, uptime samples, and incidents."""

    def __init__(self, db_path: str | Path, policy: AlertPolicy) -> None:
        self.db_path = Path(db_path)
        self.policy = policy
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None

    def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        assert self._conn is not None, "MonitorStore is not connected"
        return self._conn

    # ------------------------------------------------------------------ #
    # Maintenance / Mute window
    # ------------------------------------------------------------------ #
    def set_mute_until(self, unix_ts: float) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES ('mute_until', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(unix_ts),),
            )
            self.conn.commit()

    def get_mute_until(self) -> float:
        with self._lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key = 'mute_until'").fetchone()
        if not row or not row["value"]:
            return 0.0
        try:
            return float(row["value"])
        except ValueError:
            return 0.0

    def is_muted(self, now: Optional[float] = None) -> bool:
        ts = time.time() if now is None else now
        return self.get_mute_until() > ts

    # ------------------------------------------------------------------ #
    # Alert state machine
    # ------------------------------------------------------------------ #
    def record_check(
        self,
        check_key: str,
        label: str,
        ok: bool,
        detail: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[AlertTransition]:
        """Record a check outcome and return an AlertTransition if a notification should be sent."""
        ts = time.time() if now is None else now
        muted = self.is_muted(ts)
        cooldown_s = self.policy.cooldown_minutes * 60.0
        transition: Optional[AlertTransition] = None

        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM check_state WHERE check_key = ?",
                (check_key,),
            ).fetchone()

            prev_err = int(row["consecutive_err"]) if row else 0
            is_alerting = bool(row["is_alerting"]) if row else False
            opened_at = float(row["opened_at"]) if (row and row["opened_at"] is not None) else None
            last_alert_at = (
                float(row["last_alert_at"]) if (row and row["last_alert_at"] is not None) else None
            )

            if ok:
                new_err = 0
                if is_alerting:
                    downtime = max(0.0, ts - opened_at) if opened_at is not None else 0.0
                    is_alerting = False
                    opened_at = None
                    last_alert_at = None
                    self.conn.execute(
                        "INSERT INTO incidents (check_key, label, event_type, detail, downtime_s, ts) "
                        "VALUES (?, ?, 'RESOLVED', ?, ?, ?)",
                        (check_key, label, detail, downtime, ts),
                    )
                    if self.policy.send_recovery and not muted:
                        transition = AlertTransition(
                            event_type="RESOLVED",
                            check_key=check_key,
                            label=label,
                            detail=detail,
                            downtime_seconds=downtime,
                        )
            else:
                new_err = prev_err + 1
                if not is_alerting:
                    if new_err >= self.policy.consecutive_failures:
                        is_alerting = True
                        opened_at = ts
                        last_alert_at = ts
                        self.conn.execute(
                            "INSERT INTO incidents (check_key, label, event_type, detail, downtime_s, ts) "
                            "VALUES (?, ?, 'ALERT', ?, NULL, ?)",
                            (check_key, label, detail, ts),
                        )
                        if not muted:
                            transition = AlertTransition(
                                event_type="ALERT",
                                check_key=check_key,
                                label=label,
                                detail=detail,
                            )
                else:
                    # Ongoing incident: resend only after cooldown expires
                    if (
                        cooldown_s > 0
                        and not muted
                        and (last_alert_at is None or (ts - last_alert_at) >= cooldown_s)
                    ):
                        last_alert_at = ts
                        downtime = max(0.0, ts - opened_at) if opened_at is not None else 0.0
                        transition = AlertTransition(
                            event_type="REPEAT",
                            check_key=check_key,
                            label=label,
                            detail=detail,
                            downtime_seconds=downtime,
                        )

            self.conn.execute(
                "INSERT INTO check_state "
                "(check_key, label, consecutive_err, is_alerting, opened_at, last_alert_at, "
                " last_status_ok, last_detail, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(check_key) DO UPDATE SET "
                "label=excluded.label, consecutive_err=excluded.consecutive_err, "
                "is_alerting=excluded.is_alerting, opened_at=excluded.opened_at, "
                "last_alert_at=excluded.last_alert_at, last_status_ok=excluded.last_status_ok, "
                "last_detail=excluded.last_detail, updated_at=excluded.updated_at",
                (
                    check_key,
                    label,
                    new_err,
                    1 if is_alerting else 0,
                    opened_at,
                    last_alert_at,
                    1 if ok else 0,
                    detail,
                    ts,
                ),
            )
            self.conn.execute(
                "INSERT INTO check_samples (check_key, ok, ts) VALUES (?, ?, ?)",
                (check_key, 1 if ok else 0, ts),
            )
            self.conn.commit()

        return transition

    # ------------------------------------------------------------------ #
    # Queries for reporting (/incidents, /uptime)
    # ------------------------------------------------------------------ #
    def get_recent_incidents(self, limit: int = 12) -> list[IncidentRecord]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT check_key, label, event_type, detail, downtime_s, ts "
                "FROM incidents ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            IncidentRecord(
                check_key=r["check_key"],
                label=r["label"],
                event_type=r["event_type"],
                detail=r["detail"],
                downtime_seconds=r["downtime_s"],
                ts=r["ts"],
            )
            for r in rows
        ]

    def get_uptime_summary(self, window_hours: float = 24.0, now: Optional[float] = None) -> list[UptimeSummary]:
        ts = time.time() if now is None else now
        cutoff = ts - (window_hours * 3600.0)
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT
                    cs.check_key,
                    cs.label,
                    cs.last_status_ok,
                    COALESCE(SUM(s.ok), 0) AS ok_count,
                    COUNT(s.id) AS total_count
                FROM check_state cs
                LEFT JOIN check_samples s
                    ON s.check_key = cs.check_key AND s.ts >= ?
                GROUP BY cs.check_key, cs.label, cs.last_status_ok
                ORDER BY cs.check_key
                """,
                (cutoff,),
            ).fetchall()
        return [
            UptimeSummary(
                check_key=r["check_key"],
                label=r["label"],
                ok_samples=int(r["ok_count"]),
                total_samples=int(r["total_count"]),
                current_ok=bool(r["last_status_ok"]),
            )
            for r in rows
        ]

    def prune_old_samples(self, retention_days: int = 7, now: Optional[float] = None) -> int:
        """Keep SQLite small by pruning samples older than retention_days."""
        ts = time.time() if now is None else now
        cutoff = ts - (retention_days * 86400.0)
        with self._lock:
            cur = self.conn.execute("DELETE FROM check_samples WHERE ts < ?", (cutoff,))
            self.conn.commit()
            return cur.rowcount
