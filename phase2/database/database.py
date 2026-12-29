"""SQLite persistence for sensor snapshots. Each operation owns its connection."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from phase2.backend.schemas import Reading


DEFAULT_PATH = Path(__file__).resolve().parents[1] / "data" / "smartroom.db"


class Database:
    def __init__(self, path: Path):
        self.path = path

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS readings (
                    id INTEGER PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    temperature REAL,
                    humidity REAL,
                    motion INTEGER CHECK (motion IN (0, 1)),
                    light INTEGER CHECK (light BETWEEN 0 AND 1023),
                    voltage REAL,
                    sensors TEXT NOT NULL,
                    fingerprint BLOB NOT NULL UNIQUE
                );
                CREATE INDEX IF NOT EXISTS readings_newest
                    ON readings(timestamp DESC, id DESC);
            """)

    def insert(self, reading: Reading) -> bool:
        """Return true only after committing a new row, never for a replay."""
        # Hash the normalized fields, including nulls and all sensor metadata.
        # A different snapshot with the same publication time is still valid.
        digest = hashlib.sha256(reading.model_dump_json().encode()).digest()
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            result = db.execute("""
                INSERT INTO readings
                    (timestamp, temperature, humidity, motion, light, voltage, sensors, fingerprint)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO NOTHING
            """, (
                reading.timestamp.isoformat(timespec="microseconds"),
                reading.temperature, reading.humidity, reading.motion, reading.light,
                reading.voltage, reading.sensors.model_dump_json(), digest,
            ))
        return result.rowcount == 1

    def recent(self, limit: int) -> list[dict]:
        with closing(sqlite3.connect(self.path, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""
                SELECT timestamp, temperature, humidity, motion, light, voltage, sensors
                FROM readings ORDER BY timestamp DESC, id DESC LIMIT ?
            """, (limit,)).fetchall()
        return [dict(row, sensors=json.loads(row["sensors"])) for row in rows]

    def check(self):
        with closing(sqlite3.connect(self.path, timeout=1)) as db:
            db.execute("SELECT id FROM readings LIMIT 1").fetchone()
