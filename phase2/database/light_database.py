"""Append-only LDR transitions in the sensor database, one connection per operation."""

import sqlite3
from contextlib import closing
from pathlib import Path


class LightDatabase:
    def __init__(self, path: Path):
        self.path = Path(path).resolve()

    def _connect(self):
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=1)
        db.row_factory = sqlite3.Row
        return db

    def initialize(self):
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS light_events (
                    id INTEGER PRIMARY KEY,
                    event_type TEXT NOT NULL CHECK(event_type IN ('activated','recovered','schedule_ended')),
                    alert TEXT NOT NULL CHECK(alert IN ('too_dark','too_bright')),
                    detected_at TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    adc INTEGER CHECK(adc BETWEEN 0 AND 1023),
                    reason TEXT NOT NULL,
                    UNIQUE(alert, detected_at, event_type)
                )
            """)

    def append(self, event_type, alert, detected_at, occurred_at, adc, reason):
        with closing(self._connect()) as db, db:
            row = db.execute("""
                INSERT INTO light_events(event_type,alert,detected_at,occurred_at,adc,reason)
                VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING RETURNING *
            """, (event_type, alert, detected_at, occurred_at, adc, reason)).fetchone()
        return dict(row) if row else None

    def restore(self):
        with closing(self._connect()) as db:
            last = db.execute("SELECT * FROM light_events ORDER BY id DESC LIMIT 1").fetchone()
            recovery = db.execute("""
                SELECT occurred_at FROM light_events WHERE event_type='recovered'
                ORDER BY id DESC LIMIT 1
            """).fetchone()
        return (dict(last) if last and last["event_type"] == "activated" else None,
                recovery[0] if recovery else None)

    def history(self, limit=50):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Expected a limit between 1 and 500")
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM light_events ORDER BY id DESC LIMIT ?", (limit,)
            )]
