"""Local tests with a temporary database and no hardware or broker access."""

import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from phase2.backend.main import create_app
from phase2.backend.mqtt_subscriber import TOPIC
from phase2.database.database import Database


def unavailable(timestamp="2023-11-29T21:15:00Z"):
    # Exercise the publisher's startup state without inventing measurements.
    return {
        "timestamp": timestamp,
        "temperature": None, "humidity": None, "motion": None,
        "light": None, "voltage": None,
        "sensors": {
            name: {"available": False, "status": status, "last_valid_at": None}
            for name, status in (("dht11", "initializing"), ("pir", "warming_up"), ("ldr", "error"))
        },
    }


class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "data" / "test.db"
        self.client = self.enterContext(patch("phase2.backend.mqtt_subscriber.mqtt.Client"))()
        app = create_app(self.path)
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.sub = app.state.subscriber
        self.api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ))

    def receive(self, body, topic=TOPIC):
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.client.on_message(self.client, None, SimpleNamespace(topic=topic, payload=payload))

    async def flush(self):
        async with asyncio.timeout(4):
            while self.sub.pending.unfinished_tasks:
                await asyncio.sleep(0.01)

    async def test_health_and_resubscription(self):
        self.client.connect_async.assert_called_once_with("127.0.0.1", 1883)
        self.client.loop_start.assert_called_once()
        self.assertEqual((await self.api.get("/api/health")).json()["status"], "degraded")
        self.client.subscribe.return_value = (0, 1)
        success = SimpleNamespace(is_failure=False)
        for attempt in (1, 2):
            self.client.on_connect(self.client, None, None, success, None)
            self.client.subscribe.assert_called_with("smartroom/sensors", qos=0)
            self.assertEqual(self.client.subscribe.call_count, attempt)
            before = (await self.api.get("/api/health")).json()
            self.assertTrue(before["mqtt_connected"])
            self.assertFalse(before["mqtt_subscribed"])
            self.client.on_subscribe(self.client, None, 1, [success], None)
            self.assertEqual((await self.api.get("/api/health")).json()["status"], "ok")
            self.client.on_disconnect(self.client, None, None, success, None)
            self.assertFalse((await self.api.get("/api/health")).json()["mqtt_connected"])

    async def test_empty_and_limit_bounds(self):
        self.assertEqual((await self.api.get("/api/readings/latest")).status_code, 404)
        self.assertEqual((await self.api.get("/api/readings/history")).json(), [])
        for value in ("0", "-1", "501", "bad"):
            result = await self.api.get("/api/readings/history", params={"limit": value})
            self.assertEqual(result.status_code, 422)
        self.assertEqual((await self.api.get("/api/readings/history?limit=500")).status_code, 200)

    async def test_nulls_order_and_replay(self):
        # Actual temperature and RH from Zenodo Room A on 2023-11-29 at 21:15 UTC.
        reading = unavailable()
        reading.update(temperature=22.6, humidity=20)
        reading["sensors"]["dht11"] = {
            "available": True, "status": "ok", "last_valid_at": reading["timestamp"]
        }
        self.receive(reading)
        self.receive(dict(reversed(list(reading.items()))))
        self.receive(unavailable("2023-11-29T22:14:59.999999+01:00"))
        await self.flush()
        rows = (await self.api.get("/api/readings/history")).json()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["temperature"], 22.6)
        self.assertEqual(rows[0]["humidity"], 20)
        self.assertIsNone(rows[0]["motion"])
        self.assertEqual(rows[0]["sensors"], reading["sensors"])
        self.assertEqual(rows[1]["timestamp"], "2023-11-29T21:14:59.999999+00:00")
        self.assertEqual((await self.api.get("/api/readings/latest")).json(), rows[0])
        self.assertEqual((await self.api.get("/api/readings/history?limit=1")).json(), rows[:1])

    async def test_distinct_status_same_timestamp(self):
        snapshot = unavailable()
        self.receive(snapshot)
        snapshot["sensors"]["pir"]["status"] = "error"
        self.receive(snapshot)
        await self.flush()
        rows = (await self.api.get("/api/readings/history")).json()
        self.assertEqual([row["sensors"]["pir"]["status"] for row in rows], ["error", "warming_up"])

    async def test_bad_messages_do_not_stop_ingestion(self):
        self.receive(unavailable(), topic="smartroom/test")
        with self.assertLogs("phase2.backend.mqtt_subscriber", level="WARNING"):
            for invalid in (b"\xff", b"{", {}, None, {"timestamp": "missing-fields"}):
                self.receive(invalid)
            for field, value in (("timestamp", "2023-11-29T21:15:00"), ("humidity", 101),
                                 ("motion", 0), ("motion", True), ("light", 1024),
                                 ("voltage", "oops"), ("temperature", float("nan"))):
                self.receive({**unavailable(), field: value})
        await self.flush()
        self.assertEqual((await self.api.get("/api/readings/history")).json(), [])
        self.receive(unavailable())
        await self.flush()
        self.assertEqual((await self.api.get("/api/readings/latest")).status_code, 200)

    async def test_read_failure(self):
        with patch.object(Database, "recent", side_effect=sqlite3.OperationalError("unavailable")):
            with self.assertLogs("phase2.backend.main", level="ERROR"):
                response = await self.api.get("/api/readings/latest")
            self.assertEqual(response.status_code, 503)
        with patch.object(Database, "check", side_effect=sqlite3.OperationalError("unavailable")):
            self.assertEqual((await self.api.get("/api/health")).status_code, 503)

    async def test_locked_database_retry_and_concurrent_reads(self):
        self.receive(unavailable())
        await self.flush()
        with self.assertLogs("phase2.backend.mqtt_subscriber", level="ERROR"):
            with closing(sqlite3.connect(self.path)) as db:
                db.execute("BEGIN IMMEDIATE")
                self.receive(unavailable("2023-11-29T21:20:00Z"))
                self.assertTrue(await asyncio.to_thread(self.sub.write_failed.wait, 3))
                self.assertEqual((await self.api.get("/api/health")).status_code, 503)
                self.assertEqual(len((await self.api.get("/api/readings/history")).json()), 1)
        await self.flush()
        self.assertEqual(len((await self.api.get("/api/readings/history")).json()), 2)
        self.assertEqual((await self.api.get("/api/health")).status_code, 200)

    async def test_shutdown_drains_and_restart_persists(self):
        other = create_app(self.path)
        async with other.router.lifespan_context(other):
            self.receive(unavailable())
        self.client.disconnect.assert_called_once()
        self.client.loop_stop.assert_called_once()
        self.assertFalse(other.state.subscriber.writer.is_alive())
        self.assertEqual(len(Database(self.path).recent(10)), 1)
