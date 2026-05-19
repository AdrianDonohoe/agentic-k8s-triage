"""
memory/episodic.py — Episodic memory backed by SQLite.

Stores structured incident records: alert → diagnosis → runbook → outcome.
Provides success-rate aggregation for procedural memory re-ranking.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional


import config


@dataclass
class IncidentRecord:
    incident_id: str
    alert_payload: dict
    incident_type: str
    root_cause: str
    runbook_used: str                  # filename of chosen runbook
    remediation_steps: list[str]
    outcome: str                       # "resolved" | "escalated" | "failed"
    reasoning_steps: int               # how many LATS steps to diagnosis
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    notes: str = ""


_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS incidents (
    incident_id     TEXT PRIMARY KEY,
    timestamp       TEXT NOT NULL,
    incident_type   TEXT NOT NULL,
    root_cause      TEXT NOT NULL,
    runbook_used    TEXT NOT NULL,
    outcome         TEXT NOT NULL,
    reasoning_steps INTEGER NOT NULL,
    payload_json    TEXT NOT NULL,
    steps_json      TEXT NOT NULL,
    notes           TEXT
);
"""


class EpisodicMemory:
    """Persistent SQLite store for past incident records."""

    def __init__(self, db_path: str = str(config.SQLITE_PATH)) -> None:
        self._db_path = db_path
        # Keep a single persistent connection for :memory: databases — each new
        # sqlite3.connect(":memory:") returns a separate empty database, so the
        # table created in _init_db() would be lost on the next _conn() call.
        self._persistent_conn: sqlite3.Connection | None = None
        if db_path == ":memory:":
            self._persistent_conn = sqlite3.connect(":memory:")
            self._persistent_conn.row_factory = sqlite3.Row
        self._init_db()

    @contextmanager
    def _conn(self):
        if self._persistent_conn is not None:
            yield self._persistent_conn
            self._persistent_conn.commit()
            return
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute(_CREATE_TABLE)

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def record_incident(self, record: IncidentRecord) -> None:
        """Persist a resolved (or failed) incident."""
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO incidents
                  (incident_id, timestamp, incident_type, root_cause,
                   runbook_used, outcome, reasoning_steps,
                   payload_json, steps_json, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.incident_id,
                    record.timestamp,
                    record.incident_type,
                    record.root_cause,
                    record.runbook_used,
                    record.outcome,
                    record.reasoning_steps,
                    json.dumps(record.alert_payload),
                    json.dumps(record.remediation_steps),
                    record.notes,
                ),
            )

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def get_similar_incidents(
        self, incident_type: str, limit: int = 5
    ) -> list[IncidentRecord]:
        """Return recent incidents of the same type."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM incidents
                WHERE incident_type = ?
                ORDER BY timestamp DESC
                LIMIT ?
                """,
                (incident_type, limit),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def get_runbook_success_rates(self) -> dict[str, float]:
        """
        Aggregate success rate per runbook across all incidents.
        Returns {runbook_filename: float 0-1}.
        Used by ProceduralMemory for re-ranking.
        """
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT runbook_used,
                       COUNT(*) AS total,
                       SUM(CASE WHEN outcome = 'resolved' THEN 1 ELSE 0 END) AS resolved
                FROM incidents
                GROUP BY runbook_used
                """
            ).fetchall()
        return {
            row["runbook_used"]: row["resolved"] / row["total"]
            for row in rows
            if row["total"] > 0
        }

    def recent_incidents(self, limit: int = 20) -> list[IncidentRecord]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM incidents ORDER BY timestamp DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def count(self) -> int:
        with self._conn() as conn:
            return conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]

    def clear(self) -> None:
        """Delete all incident records."""
        with self._conn() as conn:
            conn.execute("DELETE FROM incidents")

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> IncidentRecord:
        return IncidentRecord(
            incident_id=row["incident_id"],
            alert_payload=json.loads(row["payload_json"]),
            incident_type=row["incident_type"],
            root_cause=row["root_cause"],
            runbook_used=row["runbook_used"],
            remediation_steps=json.loads(row["steps_json"]),
            outcome=row["outcome"],
            reasoning_steps=row["reasoning_steps"],
            timestamp=row["timestamp"],
            notes=row["notes"] or "",
        )
