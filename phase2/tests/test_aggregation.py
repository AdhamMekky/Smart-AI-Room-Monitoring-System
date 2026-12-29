"""Exercise the SQLite aggregation contract with temporary test fixtures only."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from phase2.ai.aggregation import aggregate_window, latest_completed_window


START = datetime(2023, 11, 29, 23, 55, tzinfo=timezone.utc)
END = START + timedelta(minutes=5)
SCHEMA = """
    CREATE TABLE readings (
        id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL, temperature REAL,
        humidity REAL, motion INTEGER, light INTEGER, voltage REAL,
        sensors TEXT NOT NULL, fingerprint BLOB NOT NULL UNIQUE
    )
"""


def at(seconds):
    return START + timedelta(seconds=seconds)


def available(seconds):
    return {"available": True, "status": "ok",
            "last_valid_at": at(seconds).isoformat().replace("+00:00", "Z")}


def unavailable(status):
    return {"available": False, "status": status, "last_valid_at": None}


def snapshot(seconds):
    return {
        "timestamp": at(seconds).isoformat(timespec="microseconds"),
        "temperature": 22.6, "humidity": 20, "motion": 0,
        "light": None, "voltage": None,
        "sensors": {"pir": available(seconds), "dht11": available(seconds // 5 * 5),
                    "ldr": unavailable("error")},
    }


def store(db, rows):
    db.execute(SCHEMA)
    db.executemany("""
        INSERT INTO readings (timestamp, temperature, humidity, motion, light,
                              voltage, sensors, fingerprint)
        VALUES (:timestamp, :temperature, :humidity, :motion, :light,
                :voltage, :sensors, randomblob(32))
    """, (dict(row, sensors=json.dumps(row["sensors"])) for row in rows))
    db.commit()


def evaluate(rows):
    with closing(sqlite3.connect(":memory:")) as db:
        store(db, rows)
        db.execute("PRAGMA query_only = ON")
        return aggregate_window(db, START, END, now=END)


class AggregationTests(unittest.TestCase):
    def setUp(self):
        self.rows = {s: snapshot(s) for s in range(0, 300, 2)}

    def assertSkipped(self, result, reason):
        self.assertEqual(result.status, "skipped")
        self.assertIsNone(result.features)
        self.assertIn(reason, result.reason)

    def test_last_completed_window_across_midnight(self):
        local = at(599.999999).astimezone(timezone(timedelta(hours=3)))
        self.assertEqual(latest_completed_window(local), (START, END))
        self.assertEqual(latest_completed_window(END), (START, END))
        self.assertEqual(latest_completed_window(at(600)), (END, at(600)))

    def test_reject_bad_boundaries_and_skip_unfinished_before_query(self):
        with closing(sqlite3.connect(":memory:")) as db:
            for start, end in ((START, at(299)), (at(1), at(301)),
                               (START.replace(tzinfo=None), END)):
                with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                    aggregate_window(db, start, end, now=END)
            result = aggregate_window(db, START, END, now=at(299.999999))
            self.assertSkipped(result, "not complete")
            self.assertIsNone(result.quality)

    def test_half_open_boundaries(self):
        self.rows[-1] = snapshot(-0.000001)
        self.rows[300] = snapshot(300)
        self.rows[-1]["motion"] = self.rows[300]["motion"] = 1
        result = evaluate(self.rows.values())
        self.assertEqual(result.quality.snapshots, 150)
        self.assertEqual(result.features.motion, 0)
        for second in (0, 299.999999):
            with self.subTest(second=second):
                row = snapshot(second)
                row["motion"] = 1
                self.assertEqual(evaluate((self.rows | {second: row}).values()).features.motion, 1)

    def test_order_zero_motion_and_ldr_independence(self):
        result = evaluate(self.rows.values())
        self.assertEqual(result.status, "ready")
        self.assertIsNone(result.reason)
        self.assertEqual(result.features._fields, ("temperature", "humidity", "motion"))
        self.assertEqual(result.features, (22.6, 20.0, 0))
        self.assertEqual(result.quality.pir_coverage, 1.0)
        for second, row in self.rows.items():
            row.update(light=1023, voltage=3.3)
            row["sensors"]["ldr"] = available(second)
        self.assertEqual(evaluate(self.rows.values()), result)

    def test_single_motion_event_in_middle(self):
        self.rows[120]["motion"] = 1
        self.assertEqual(evaluate(self.rows.values()).features.motion, 1)

    def test_choose_latest_observation_as_a_pair_despite_last_error(self):
        latest = self.rows[296]
        latest.update(temperature=23, humidity=42)
        self.rows[298].update(temperature=None, humidity=None)
        self.rows[298]["sensors"]["dht11"] = unavailable("error")
        result = evaluate(reversed(self.rows.values()))
        self.assertEqual(result.features, (23, 42, 0))
        self.assertEqual(result.quality.dht11_last_valid_at, at(295))
        self.assertEqual(result.quality.dht11_age_seconds, 5)

    def test_dht_freshness_uses_observation_time_inclusive_limit(self):
        for s in range(290, 300, 2):
            self.rows[s]["sensors"]["dht11"] = available(290)
        self.assertEqual(evaluate(self.rows.values()).status, "ready")
        for s in range(290, 300, 2):
            self.rows[s]["sensors"]["dht11"] = available(289.999999)
        self.assertSkipped(evaluate(self.rows.values()), "older than 10")

    def test_no_dht_pair(self):
        for row in self.rows.values():
            row.update(temperature=None, humidity=None)
            row["sensors"]["dht11"] = unavailable("stale")
        self.assertSkipped(evaluate(self.rows.values()), "No valid DHT11")

    def test_empty_window(self):
        self.assertSkipped(evaluate([]), "No stored snapshots")

    def test_coverage_cutoff_even_with_motion_and_duplicate_timestamp(self):
        self.rows[2]["motion"] = 1
        rows = [r for s, r in self.rows.items() if s % 20]
        result = evaluate(rows)
        self.assertEqual(result.quality.pir_coverage, 0.90)
        self.assertEqual(result.features.motion, 1)
        duplicate = snapshot(2)
        duplicate.update(motion=1, light=1023, voltage=3.3)
        duplicate["sensors"]["ldr"] = available(2)
        rows[-1] = duplicate
        self.assertSkipped(evaluate(rows), "134/150")

    def test_pir_gap_at_start_middle_or_end(self):
        for first in (0, 102, 290):
            with self.subTest(first=first):
                rows = [r for s, r in self.rows.items() if not first <= s < first + 10]
                if first == 0:
                    self.assertEqual(evaluate(rows).status, "ready")  # first at 10s
                    rows.pop(0)
                result = evaluate(rows)
                self.assertEqual(result.quality.max_pir_gap_seconds, 12)
                self.assertSkipped(result, "PIR gap")

    def test_pir_startup_invalidates_even_one_snapshot(self):
        for status in ("initializing", "warming_up"):
            with self.subTest(status=status):
                self.rows[100]["motion"] = None
                self.rows[100]["sensors"]["pir"] = unavailable(status)
                self.assertSkipped(evaluate(self.rows.values()), "warming up")

    def test_unavailable_pir_does_not_count_as_no_motion(self):
        for s in range(0, 300, 20):
            self.rows[s]["motion"] = None
            self.rows[s]["sensors"]["pir"] = unavailable("stale")
        result = evaluate(self.rows.values())
        self.assertEqual(result.quality.valid_pir_snapshots, 135)
        self.assertEqual(result.features.motion, 0)
        self.rows[2]["motion"] = None
        self.rows[2]["sensors"]["pir"] = unavailable("error")
        self.assertSkipped(evaluate(self.rows.values()), "134/150")

    def test_old_pir_activity_is_not_carried_forward(self):
        for s, observed in ((0, -1), (80, 77)):
            self.rows[s]["motion"] = 1
            self.rows[s]["sensors"]["pir"] = available(observed)
        result = evaluate(self.rows.values())
        self.assertEqual(result.quality.valid_pir_snapshots, 148)
        self.assertEqual(result.features.motion, 0)

    def test_inconsistent_metadata_and_partial_values_skip(self):
        for bad in ({"sensors": {}}, {"motion": None}, {"temperature": None},
                    {"humidity": 101}, {"motion": 2}):
            with self.subTest(bad=bad):
                self.rows[100] = snapshot(100) | bad
                self.assertSkipped(evaluate(self.rows.values()), "Invalid sensor data")
        for bad in ({"available": False}, {"status": "unknown"}, {"last_valid_at": None},
                    {"last_valid_at": "bad"}, {"last_valid_at": at(101).isoformat()}):
            with self.subTest(bad=bad):
                self.rows[100] = snapshot(100)
                self.rows[100]["sensors"]["pir"].update(bad)
                self.assertSkipped(evaluate(self.rows.values()), "Invalid sensor data")

    def test_same_observation_cannot_have_conflicting_values(self):
        self.rows[298]["humidity"] = 42  # Same DHT11 observation as at 296s.
        self.assertSkipped(evaluate(self.rows.values()), "conflicting DHT11")
        self.rows[298] = snapshot(298)
        self.rows[298]["sensors"]["pir"] = available(296)
        self.rows[298]["motion"] = 1
        self.assertSkipped(evaluate(self.rows.values()), "conflicting PIR")

    def test_read_only_reader_sees_committed_history_without_changing_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.db"
            with closing(sqlite3.connect(path)) as writer:
                store(writer, self.rows.values())
                history = "SELECT * FROM readings ORDER BY id"
                before = writer.execute(history).fetchall()
                writer.execute("UPDATE readings SET motion = 1 WHERE id = 1")
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                    result = aggregate_window(reader, START, END, now=END)
                    self.assertEqual(result.features.motion, 0)
                    self.assertEqual(reader.total_changes, 0)
                    self.assertEqual(reader.execute(history).fetchall(), before)
                writer.rollback()
                self.assertEqual(writer.execute(history).fetchall(), before)


if __name__ == "__main__":
    unittest.main()
