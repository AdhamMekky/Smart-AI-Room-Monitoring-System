"""One Paho network loop and one SQLite writer for the local sensor topic."""

import logging
import sqlite3
import threading
from collections.abc import Callable
from queue import Empty, Full, Queue

import paho.mqtt.client as mqtt
from pydantic import ValidationError

from phase2.backend.schemas import Reading
from phase2.database.database import Database


HOST = "127.0.0.1"
TOPIC = "smartroom/sensors"
logger = logging.getLogger(__name__)


class Subscriber:
    def __init__(self, database: Database, port: int = 1883, *,
                 on_saved: Callable[[Reading], None] | None = None,
                 on_gap: Callable[[], None] | None = None):
        self.database = database
        self.on_saved = on_saved
        self.on_gap = on_gap
        self.port = port
        self.connected = threading.Event()
        self.subscribed = threading.Event()
        self.write_failed = threading.Event()
        self.stopping = threading.Event()
        self.pending: Queue[Reading] = Queue(maxsize=120)
        self.writer = threading.Thread(target=self._write, name="sqlite-writer")
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.on_connect = self._on_connect
        self.client.on_connect_fail = self._on_connect_fail
        self.client.on_subscribe = self._on_subscribe
        self.client.on_message = self._on_message
        self.client.on_disconnect = self._on_disconnect
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)

    def start(self):
        self.writer.start()
        self.client.connect_async(HOST, self.port)
        self.client.loop_start()

    def stop(self):
        # Stop accepting messages before draining the SQLite queue.
        try:
            self.client.disconnect()
            self.client.loop_stop()
        finally:
            self.connected.clear()
            self.subscribed.clear()
            self.stopping.set()
            self.writer.join()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        self.subscribed.clear()
        if reason_code.is_failure:
            self.connected.clear()
            logger.warning("MQTT connection refused: %s", reason_code)
            return
        self.connected.set()
        # A fresh subscription is required after every reconnect.
        rc, _ = client.subscribe(TOPIC, qos=0)
        if rc != mqtt.MQTT_ERR_SUCCESS:
            logger.error("MQTT subscription failed: %s", mqtt.error_string(rc))

    def _on_subscribe(self, client, userdata, mid, reason_codes, properties):
        if not reason_codes or any(code.is_failure for code in reason_codes):
            logger.error("Broker refused subscription to %s", TOPIC)
            return
        self.subscribed.set()
        logger.info("Subscribed to %s", TOPIC)

    def _on_connect_fail(self, client, userdata):
        logger.warning("MQTT broker unavailable. Retrying connection.")

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected.clear()
        self.subscribed.clear()
        if self.on_gap:
            self.on_gap()
        if reason_code.is_failure:
            logger.warning("MQTT disconnected: %s. Reconnecting.", reason_code)

    def _on_message(self, client, userdata, message):
        if message.topic != TOPIC:
            return
        try:
            reading = Reading.model_validate_json(message.payload)
            self.pending.put_nowait(reading)
        except ValidationError as exc:
            logger.warning("Ignoring invalid sensor message (%d validation errors)", exc.error_count())
            if self.on_gap:
                self.on_gap()
        except Full:
            logger.error("Database queue full. Dropping snapshot at %s", reading.timestamp)
            if self.on_gap:
                self.on_gap()

    def _write(self):
        while not self.stopping.is_set() or not self.pending.empty():
            try:
                reading = self.pending.get(timeout=0.25)
            except Empty:
                continue
            try:
                while True:
                    try:
                        inserted = self.database.insert(reading)
                        self.write_failed.clear()
                        break
                    except sqlite3.Error:
                        if not self.write_failed.is_set():
                            logger.exception("SQLite write failed. Retrying queued snapshot.")
                        self.write_failed.set()
                        if self.stopping.wait(1):
                            logger.error("Shutdown with %d unsaved snapshots", 1 + self.pending.qsize())
                            return
                if inserted and self.on_saved:
                    try:
                        self.on_saved(reading)
                    except Exception:
                        # Delivery errors must never retry an already committed insert.
                        logger.exception("Unable to notify dashboard clients")
            finally:
                self.pending.task_done()
