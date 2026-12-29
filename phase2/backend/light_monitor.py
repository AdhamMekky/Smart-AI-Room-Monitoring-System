"""A bounded post-commit consumer, independent of the MQTT and AI threads."""

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from queue import Empty, Full, Queue

from phase2.backend.light_rules import LightRules


logger = logging.getLogger(__name__)


def utc_now():
    return datetime.now(timezone.utc)


class LightMonitor(threading.Thread):
    def __init__(self, config, database, notify):
        super().__init__(name="smartroom-light", daemon=True)
        self.pending = Queue(maxsize=32)
        self._stopping = threading.Event()
        self._overflow = threading.Event()
        self._lock = threading.Lock()
        self._notify = notify
        database.initialize()
        self.rules = LightRules(config, database)
        now = utc_now()
        self.rules.interrupt(now)
        self.rules.tick(now)
        self._status = self.rules.status()

    def status(self):
        with self._lock:
            return self._status.copy()

    def saved(self, reading):
        try:
            self.pending.put_nowait(reading)
        except Full:
            self._overflow.set()

    def disconnected(self):
        # Queue the break alongside samples. Older readings still being written
        # by the sensor thread must not cross this cutoff after reconnection.
        self.saved(utc_now())

    def _process(self, item):
        now = utc_now()
        event = None
        try:
            if self._overflow.is_set():
                self._overflow.clear()
                self.rules.interrupt(now)
            if isinstance(item, datetime):
                self.rules.interrupt(item)
                item = None
            event = self.rules.tick(now) if item is None else self.rules.evaluate(item, now)
        except sqlite3.Error:
            logger.exception("Light event storage failed, restarting continuity checks")
            self.rules.interrupt(now)
        current = self.rules.status()
        with self._lock:
            previous, self._status = self._status, current
        # Ordinary ADC changes already travel on /ws/readings.
        if event or any(current[k] != previous[k] for k in
                        ("state", "sensor_available", "pending_since", "recovery_since")):
            self._notify({**current, "event": event})

    def run(self):
        while not self._stopping.is_set() or not self.pending.empty():
            try:
                item = self.pending.get(timeout=0.5)
            except Empty:
                self._process(None)  # Detect silence even with no MQTT traffic.
            else:
                try:
                    self._process(item)
                finally:
                    self.pending.task_done()

    def stop(self):
        self._stopping.set()
        self.join()
