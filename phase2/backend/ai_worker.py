"""Prediction thread. Deploy ONE Uvicorn worker per sensor database.

After sensor database initialization, pass AIDatabase(database.path) to AIWorker.
start() returns immediately. For async shutdown use asyncio.to_thread(worker.stop).
Importing this module starts nothing and does not import the model dependencies.
"""

import json
import logging
import math
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone

from phase2.ai.aggregation import aggregate_window, latest_completed_window
from phase2.ai.preprocessing import INTERVAL
from phase2.database.ai_database import AIDatabase


logger = logging.getLogger(__name__)


class AIWorker(threading.Thread):
    """One serial producer. Never hold a SQLite transaction during inference."""

    def __init__(self, database: AIDatabase, *, grace_seconds: float = 15,
                 max_windows: int = 12):
        super().__init__(name="smartroom-ai", daemon=True)
        if not 0 <= grace_seconds < INTERVAL.total_seconds():
            raise ValueError("Grace must be between 0 and 300 seconds, excluding 300")
        if type(max_windows) is not int or max_windows < 1:
            raise ValueError("max_windows must be a positive integer")
        self.database = database
        self.grace = timedelta(seconds=grace_seconds)
        self.max_windows = max_windows
        self._stopping = threading.Event()
        self._cycle_lock = threading.Lock()
        self.retrying = threading.Event()
        self.model_status = "pending"
        self._model = None
        self._model_id = "isolation_forest:unavailable"
        self._pending = None

    def _load(self):
        if self._model is not None:
            return None
        self.model_status = "loading"
        try:
            from phase2.ai.predict import METADATA_PATH, load_model

            metadata = json.loads(METADATA_PATH.read_text(encoding="utf-8"))
            self._model_id = "isolation_forest:sha256:" + metadata["model_sha256"]
            model = load_model()  # Verifies the trusted local file and feature order.
            if model.contamination != 0.01:
                raise ValueError("Unexpected model contamination")
            self._model = model
            self.model_status = "available"
        except Exception as exc:
            self.model_status = "unavailable"
            logger.exception("AI model unavailable")
            return f"Model unavailable ({type(exc).__name__}): {exc}"
        return None

    def _outcome(self, window, load_error):
        if window.status == "skipped":
            return {}
        if load_error:
            return {"error": load_error}
        try:
            from phase2.ai.predict import predict

            prediction = predict(self._model, **window.features._asdict())
            score = prediction["anomaly_score"]
            if not math.isfinite(score):
                raise ValueError("Non-finite anomaly score")
            return {"classification": prediction["label"], "anomaly_score": score}
        except Exception as exc:
            logger.exception("Inference failed for %s", window.window_start)
            return {"error": f"Inference failed ({type(exc).__name__}): {exc}"}

    def _first_due(self, end):
        # Advance only after a committed outcome. Cap downtime recovery at one
        # hour by default, including the latest eligible five-minute interval.
        earliest = end - self.max_windows * INTERVAL
        latest = self.database.latest()
        if latest:
            return max(earliest, datetime.fromisoformat(latest["window_end"]))
        # On first use don't manufacture history before sensor collection began.
        with closing(self.database.reader()) as db:
            first = db.execute("SELECT MIN(timestamp) FROM readings").fetchone()[0]
        if first is None:
            return end - INTERVAL
        _, first_start = latest_completed_window(datetime.fromisoformat(first))
        return max(earliest, first_start)

    def run_once(self, now: datetime | None = None) -> int:
        """Synchronous bounded pass for the worker thread or an offline test.

        Database errors propagate to run() for retry. A failed write keeps one
        outcome in memory so a temporary lock need not repeat the prediction.
        """
        with self._cycle_lock:
            current = now or datetime.now(timezone.utc)
            if current.utcoffset() is None:
                raise ValueError("Expected a timezone-aware current time")
            current = current.astimezone(timezone.utc)
            _, end = latest_completed_window(current - self.grace)
            self.database.initialize()
            start = self._first_due(end)
            if start >= end or self._stopping.is_set():
                return 0
            load_error = self._load()
            saved = 0
            while start < end and not self._stopping.is_set():
                if self._pending is None or self._pending[0].window_start != start:
                    with closing(self.database.reader()) as db:
                        window = aggregate_window(db, start, start + INTERVAL, now=current)
                    outcome = self._outcome(window, load_error)
                    self._pending = (window, dict(model_id=self._model_id, **outcome))
                window, fields = self._pending
                saved += self.database.save(window, **fields)
                self._pending = None
                start += INTERVAL
            return saved

    def run(self):
        while not self._stopping.is_set():
            now = datetime.now(timezone.utc)
            try:
                self.run_once(now)
                self.retrying.clear()
                # A restart may have no windows due. Check model availability
                # immediately on this thread even when there is no backlog.
                if self.model_status == "pending" and not self._stopping.is_set():
                    self._load()
                _, end = latest_completed_window(now - self.grace)
                wake_at = end + INTERVAL + self.grace
                delay = max(0, (wake_at - datetime.now(timezone.utc)).total_seconds())
            except Exception:
                # A database outage cannot reliably record its own error. Keep
                # the cursor unchanged and retry independently of sensor ingestion.
                self.retrying.set()
                logger.exception("AI processing interrupted, retrying in 10 seconds")
                delay = 10
            self._stopping.wait(delay)

    def stop(self):
        """Interrupt the wait and let any in-flight window finish before returning."""
        self._stopping.set()
        if self.ident is not None:
            self.join()
