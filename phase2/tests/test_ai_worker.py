"""Worker integration tests. Use only temporary databases and the trusted local model."""

import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from phase2.ai import predict
from phase2.ai.aggregation import aggregate_window
from phase2.backend.ai_worker import AIWorker
from phase2.database.ai_database import AIDatabase
from phase2.database.database import Database
from phase2.tests.test_aggregation import START, END, at, snapshot


class AIWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = predict.load_model()

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "sensor data.db"
        Database(self.path).initialize()
        self.db = AIDatabase(self.path)
        self.worker = AIWorker(self.db)
        self.load = self.enterContext(patch.object(predict, "load_model", return_value=self.model))

    def add_readings(self, start=0, end=300):
        # Reuse the aggregation fixtures, with the user's validated Pi feature values.
        def rows():
            for second in range(start, end, 2):
                row = snapshot(second)
                yield row["timestamp"], row["motion"], json.dumps(row["sensors"])

        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany("""
                INSERT INTO readings (timestamp, temperature, humidity, motion, sensors, fingerprint)
                VALUES (?, 20.8, 47.0, ?, ?, randomblob(32))
            """, rows())

    def test_real_prediction_quality_and_unchanged_sensor_history(self):
        self.add_readings()
        with closing(self.db.reader()) as reader:
            before = reader.execute("SELECT * FROM readings ORDER BY id").fetchall()
            self.assertEqual(self.worker.run_once(at(315)), 1)
            self.assertEqual(reader.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(reader.execute("SELECT * FROM readings ORDER BY id").fetchall(), before)
        row = self.db.latest()
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["window_start"], START.isoformat())
        self.assertEqual(row["window_end"], END.isoformat())
        self.assertEqual(datetime.fromisoformat(row["created_at"]).utcoffset(), timedelta(0))
        self.assertEqual((row["temperature"], row["humidity"], row["motion"]), (20.8, 47.0, 0))
        expected = predict.predict(self.model, temperature=20.8, humidity=47.0, motion=0)
        self.assertEqual(row["classification"], expected["label"])
        self.assertEqual(row["anomaly_score"], expected["anomaly_score"])
        self.assertIsNone(row["reason"])
        self.assertEqual(row["quality"]["snapshots"], 150)
        self.assertEqual(row["quality"]["pir_coverage"], 1)
        self.assertEqual(row["quality"]["dht11_age_seconds"], 5)
        self.assertTrue(row["model_id"].endswith(predict.sha256(predict.MODEL_PATH)))
        json.dumps(row, allow_nan=False)

    def test_signed_scores_and_one_model_load_for_three_windows(self):
        self.add_readings(end=900)
        # Exercise the real predict() threshold, controlling only the estimator's margin.
        detector = Mock(contamination=0.01)
        detector.decision_function.side_effect = [[0.25], [0.0], [-0.25]]
        self.load.return_value = detector
        self.assertEqual(self.worker.run_once(at(615)), 2)
        self.assertEqual(self.worker.run_once(at(915)), 1)
        self.load.assert_called_once_with()
        self.assertEqual([(r["classification"], r["anomaly_score"]) for r in self.db.history()],
                         [("anomaly", 0.25), ("normal", 0.0), ("normal", -0.25)])
        self.assertEqual(len(self.db.history(2)), 2)

    def test_skipped_windows_never_invoke_predict(self):
        self.add_readings(end=2)
        with patch.object(predict, "predict") as classify:
            self.assertEqual(self.worker.run_once(at(615)), 2)
            classify.assert_not_called()
        rows = self.db.history()
        self.assertEqual([r["quality"]["snapshots"] for r in rows], [0, 1])
        for row in rows:
            self.assertEqual(row["status"], "skipped")
            self.assertTrue(row["reason"])
            for field in ("temperature", "humidity", "motion", "classification", "anomaly_score"):
                self.assertIsNone(row[field])

    def test_duplicate_prevention_before_inference_and_at_insert(self):
        self.add_readings()
        with patch.object(predict, "predict", wraps=predict.predict) as classify:
            self.assertEqual(self.worker.run_once(at(315)), 1)
            self.assertEqual(self.worker.run_once(at(316)), 0)
            self.assertEqual(AIWorker(self.db).run_once(at(599)), 0)
            classify.assert_called_once_with(self.model, temperature=20.8, humidity=47.0, motion=0)
        original = self.db.latest()
        with closing(self.db.reader()) as reader:
            window = aggregate_window(reader, START, END, now=END)
        self.assertFalse(self.db.save(window, model_id="retry", error="late failure"))
        self.assertEqual(self.db.history(), [original])

    def test_grace_period_includes_late_commits_and_crosses_midnight(self):
        self.add_readings(end=250)
        for instant in (at(299.999999), END, at(314.999999)):
            self.assertEqual(self.worker.run_once(instant), 0)
        self.load.assert_not_called()
        self.add_readings(start=250)
        local = at(315).astimezone(timezone(timedelta(hours=3)))
        self.assertEqual(self.worker.run_once(local), 1)
        self.assertEqual(self.db.latest()["status"], "completed")
        self.assertEqual(self.worker.run_once(at(614.999999)), 0)
        self.assertEqual(self.worker.run_once(at(615)), 1)
        self.assertEqual(self.db.latest()["window_start"], END.isoformat())

    def test_configurable_grace_and_invalid_arguments(self):
        self.add_readings()
        self.assertEqual(AIWorker(self.db, grace_seconds=0).run_once(END), 1)
        for options in ({"grace_seconds": -1}, {"max_windows": 0}):
            with self.assertRaises(ValueError):
                AIWorker(self.db, **options)
        with self.assertRaises(ValueError):
            self.worker.run_once(END.replace(tzinfo=None))
        for limit in (0, 501, 1.5, True):
            with self.assertRaises(ValueError):
                self.db.history(limit)

    def test_bounded_restart_recovery_processes_oldest_due_first(self):
        self.add_readings(end=1500)
        self.assertEqual(self.worker.run_once(at(315)), 1)
        restarted = AIWorker(AIDatabase(self.path), max_windows=2)
        with patch.object(restarted.database, "save", wraps=restarted.database.save) as save:
            self.assertEqual(restarted.run_once(at(1515)), 2)
            self.assertEqual([c.args[0].window_start for c in save.call_args_list], [at(900), at(1200)])
        self.assertEqual(restarted.run_once(at(1515)), 0)
        self.assertEqual([r["window_start"] for r in self.db.history()],
                         [at(1200).isoformat(), at(900).isoformat(), START.isoformat()])

    def test_model_unavailable_persists_error_then_recovers_for_next_window(self):
        self.add_readings(end=600)
        self.load.side_effect = [FileNotFoundError("model unavailable"), self.model]
        with self.assertLogs("phase2.backend.ai_worker", level="ERROR"):
            self.assertEqual(self.worker.run_once(at(315)), 1)
        failed = self.db.latest()
        self.assertEqual(failed["status"], "error")
        self.assertIn("FileNotFoundError", failed["reason"])
        self.assertEqual(failed["temperature"], 20.8)
        self.assertIsNone(failed["classification"])
        self.assertIsNone(failed["anomaly_score"])
        self.assertEqual(self.worker.run_once(at(615)), 1)
        self.assertEqual(self.db.latest()["status"], "completed")
        self.assertEqual(self.db.history()[1], failed)

    def test_failed_inference_and_nonfinite_scores_are_errors(self):
        self.add_readings(end=600)
        with patch.object(predict, "predict", side_effect=[
            ValueError("invalid input"), {"label": "normal", "anomaly_score": float("nan")}
        ]), self.assertLogs("phase2.backend.ai_worker", level="ERROR"):
            self.assertEqual(self.worker.run_once(at(615)), 2)
        for row in self.db.history():
            self.assertEqual(row["status"], "error")
            self.assertIsNone(row["classification"])
            self.assertIsNone(row["anomaly_score"])
            self.assertIn("Inference failed", row["reason"])

    def test_failed_write_retries_same_result_without_reinference(self):
        self.add_readings()
        with patch.object(predict, "predict", wraps=predict.predict) as classify:
            with patch.object(self.db, "save", side_effect=sqlite3.OperationalError("locked")):
                with self.assertRaises(sqlite3.OperationalError):
                    self.worker.run_once(at(315))
            self.assertIsNone(self.db.latest())
            self.assertEqual(self.worker.run_once(at(325)), 1)
            classify.assert_called_once()

    def test_missing_database_is_not_created_and_thread_stops_during_retry(self):
        missing = self.path.with_name("missing.db")
        worker = AIWorker(AIDatabase(missing))
        self.addCleanup(worker.stop)
        attempted = threading.Event()
        with patch("phase2.backend.ai_worker.logger.exception",
                   side_effect=lambda *args: attempted.set()):
            worker.start()
            self.assertTrue(attempted.wait(3))
            self.assertTrue(worker.is_alive())
            worker.stop()
        self.assertFalse(worker.is_alive())
        self.assertFalse(missing.exists())

    def test_clean_shutdown_interrupts_wait_and_is_repeatable(self):
        self.add_readings()
        finished = threading.Event()
        run_once = self.worker.run_once

        def one_cycle(now):
            run_once(at(315))
            finished.set()

        self.addCleanup(self.worker.stop)
        with patch.object(self.worker, "run_once", side_effect=one_cycle):
            self.worker.start()
            self.assertTrue(finished.wait(5))
            self.worker.stop()
            self.worker.stop()
        self.assertFalse(self.worker.is_alive())
        self.assertEqual(self.db.latest()["status"], "completed")
