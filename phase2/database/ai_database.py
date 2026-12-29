"""Append-only AI results in the existing sensor database. No schema changes to readings."""

import json
import logging
import math
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from phase2.ai.aggregation import WindowResult, latest_completed_window


logger = logging.getLogger(__name__)


def _result(row: sqlite3.Row) -> dict:
    return dict(row, quality=json.loads(row["quality"]))


class AIDatabase:
    def __init__(self, path: Path, *, on_saved: Callable[[dict], None] | None = None):
        self.path = Path(path).expanduser().resolve()
        self.on_saved = on_saved

    def reader(self):
        """The caller closes this independent, read-only connection."""
        return sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=2)

    def _writer(self):
        # A typo must never silently create a second, empty sensor database.
        return sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=2)

    def initialize(self):
        with closing(self._writer()) as db, db:
            db.execute("SELECT timestamp FROM readings LIMIT 0")
            db.execute("""
                CREATE TABLE IF NOT EXISTS ai_predictions (
                    window_start TEXT PRIMARY KEY NOT NULL,
                    window_end TEXT NOT NULL,
                    temperature REAL,
                    humidity REAL CHECK (humidity BETWEEN 0 AND 100),
                    motion INTEGER CHECK (motion IN (0, 1)),
                    classification TEXT CHECK (classification IN ('normal', 'anomaly')),
                    anomaly_score REAL,
                    status TEXT NOT NULL CHECK (status IN ('completed', 'skipped', 'error')),
                    reason TEXT,
                    quality TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    CHECK (
                        (status = 'completed' AND reason IS NULL
                         AND temperature IS NOT NULL AND humidity IS NOT NULL
                         AND motion IS NOT NULL AND classification IS NOT NULL
                         AND anomaly_score IS NOT NULL)
                        OR
                        (status != 'completed' AND length(trim(reason)) > 0
                         AND reason IS NOT NULL AND classification IS NULL
                         AND anomaly_score IS NULL)
                    )
                )
            """)

    def save(self, window: WindowResult, *, model_id: str, classification=None,
             anomaly_score=None, error: str | None = None) -> bool:
        """Insert once. All three outcomes are final for this window."""
        start, end = latest_completed_window(window.window_end)
        if (start, end) != (window.window_start, window.window_end) or window.quality is None:
            raise ValueError("Expected a complete, aligned aggregation result")
        if anomaly_score is not None and not math.isfinite(anomaly_score):
            raise ValueError("Non-finite anomaly score")
        quality = asdict(window.quality)
        quality["pir_coverage"] = window.quality.pir_coverage
        observed = window.quality.dht11_last_valid_at
        if observed is not None:
            quality["dht11_last_valid_at"] = observed.astimezone(timezone.utc).isoformat()
        status = "skipped" if window.status == "skipped" else "completed"
        if error is not None:
            status = "error"
        with closing(self._writer()) as db, db:
            db.row_factory = sqlite3.Row
            row = db.execute("""
                INSERT INTO ai_predictions (
                    window_start, window_end, temperature, humidity, motion,
                    classification, anomaly_score, status, reason, quality, model_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(window_start) DO NOTHING
                RETURNING *
            """, (
                start.isoformat(), end.isoformat(), *(window.features or (None, None, None)),
                classification, anomaly_score, status, error or window.reason,
                json.dumps(quality, allow_nan=False), model_id, datetime.now(timezone.utc).isoformat(),
            )).fetchone()
        # The transaction has now committed. Conflicts return no row, and
        # commit failures raise above. A notification failure cannot undo a save.
        if row is None:
            return False
        if self.on_saved is not None:
            try:
                self.on_saved(_result(row))
            except Exception:
                logger.exception("AI window saved but live notification failed")
        return True

    def latest(self) -> dict | None:
        rows = self.history(1)
        return rows[0] if rows else None

    def history(self, limit: int = 100) -> list[dict]:
        """Newest windows first, with JSON-ready quality details and UTC timestamps."""
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer from 1 to 500")
        with closing(self.reader()) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM ai_predictions ORDER BY window_start DESC LIMIT ?", (limit,)
            )
            return [_result(row) for row in rows]
