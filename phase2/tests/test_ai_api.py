"""FastAPI AI integration over loopback sockets with isolated SQLite and mocked MQTT."""

import asyncio
import json
import socket
import sqlite3
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager, closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import uvicorn
from websockets.asyncio.client import connect

from phase2.ai import predict
from phase2.ai.aggregation import aggregate_window
from phase2.backend.main import create_app
from phase2.backend.mqtt_subscriber import TOPIC
from phase2.database.ai_database import AIDatabase
from phase2.tests.test_aggregation import START, END, at, snapshot, store
from phase2.tests.test_backend import unavailable


class AIIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "ai tests.db"
        with closing(sqlite3.connect(self.path)) as db:
            store(db, (snapshot(s) for s in range(0, 300, 2)))
        self.mqtt = self.enterContext(patch("phase2.backend.mqtt_subscriber.mqtt.Client"))
        # Start before the fixture's first window closes. Advance only the AI
        # clock, keeping real network timeouts and event-loop timers intact.
        self.clock = self.enterContext(patch("phase2.backend.ai_worker.datetime", wraps=datetime))
        self.clock.now.return_value = at(15)

    @asynccontextmanager
    async def server(self):
        app = create_app(self.path)
        with closing(socket.socket()) as listener:
            listener.bind(("127.0.0.1", 0))
            host = f"127.0.0.1:{listener.getsockname()[1]}"
            config = uvicorn.Config(app, ws="websockets-sansio", log_config=None,
                                    log_level="error", access_log=False)
            server = uvicorn.Server(config)
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(8):
                    while not server.started:
                        if task.done():
                            task.result()
                            self.fail("Uvicorn startup failed")
                        await asyncio.sleep(0.01)
                    while app.state.ai_worker.model_status in ("pending", "loading"):
                        await asyncio.sleep(0.01)
                self.base = f"ws://{host}"
                async with httpx.AsyncClient(base_url=f"http://{host}", trust_env=False) as api:
                    self.api = api
                    yield app
            finally:
                server.should_exit = True
                await asyncio.wait_for(task, 8)

    def browser(self, path="/ws/ai"):
        return connect(self.base + path, open_timeout=3, close_timeout=2, proxy=None)

    async def receive(self, ws):
        return json.loads(await asyncio.wait_for(ws.recv(), 3))

    async def test_automatic_start_grace_shutdown_and_restart_persistence(self):
        self.clock.now.return_value = at(315)
        async with self.server() as app:
            worker = app.state.ai_worker
            async with asyncio.timeout(5):
                while (await self.api.get("/api/ai/latest")).status_code == 404:
                    await asyncio.sleep(0.01)
            status = (await self.api.get("/api/ai/status")).json()
            self.assertTrue(status["worker_running"])
            self.assertFalse(status["worker_retrying"])
            self.assertTrue(status["model_available"])
            self.assertEqual(status["grace_seconds"], 15)
            row = status["latest"]
            self.assertEqual(row["status"], "completed")
            self.assertEqual(row["window_end"], END.isoformat())
            self.assertEqual(row["quality"]["snapshots"], 150)
            self.assertNotIn("light", row)
            self.assertEqual(row, (await self.api.get("/api/ai/latest")).json())
            self.assertEqual(worker.database.path, self.path.resolve())
        self.assertFalse(worker.is_alive())
        with patch.object(predict, "predict") as classify:
            async with self.server() as second:
                self.assertIsNot(worker, second.state.ai_worker)
                self.assertEqual((await self.api.get("/api/ai/history")).json(), [row])
                classify.assert_not_called()

    async def test_overlapping_lifespans_share_worker(self):
        async with self.server() as app:
            other = create_app(self.path)
            async with other.router.lifespan_context(other):
                self.assertIs(other.state.ai_worker, app.state.ai_worker)
            self.assertTrue(app.state.ai_worker.is_alive())
        self.assertFalse(app.state.ai_worker.is_alive())

    async def test_empty_rest_limits_and_unavailable_database(self):
        async with self.server():
            self.assertIsNone((await self.api.get("/api/ai/status")).json()["latest"])
            self.assertEqual((await self.api.get("/api/ai/latest")).status_code, 404)
            self.assertEqual((await self.api.get("/api/ai/history?limit=500")).json(), [])
            for limit in ("0", "-1", "501", "bad"):
                self.assertEqual((await self.api.get(f"/api/ai/history?limit={limit}")).status_code, 422)
            with patch.object(AIDatabase, "reader", side_effect=sqlite3.OperationalError("offline")):
                with self.assertLogs("phase2.backend.main", level="ERROR"):
                    for route in ("history", "latest", "status"):
                        self.assertEqual((await self.api.get(f"/api/ai/{route}")).status_code, 503)
            self.assertEqual((await self.api.get("/api/health")).status_code, 200)

    async def test_two_clients_only_after_commit_and_no_duplicate_event(self):
        entered, release = threading.Event(), threading.Event()

        class PausedCommit(sqlite3.Connection):
            def __exit__(self, *args):
                if self.in_transaction:
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("Test commit not released")
                return super().__exit__(*args)

        async with self.server() as app, self.browser() as first, self.browser() as second:
            worker = app.state.ai_worker
            db = worker.database
            with patch.object(db, "_writer", side_effect=lambda: sqlite3.connect(
                self.path, factory=PausedCommit
            )):
                task = asyncio.create_task(asyncio.to_thread(worker.run_once, at(315)))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                    self.assertEqual((await self.api.get("/api/ai/history")).json(), [])
                    for client in (first, second):
                        with self.assertRaises(TimeoutError):
                            await asyncio.wait_for(client.recv(), 0.1)
                finally:
                    release.set()
                    await task
            row = await self.receive(first)
            self.assertEqual(row, await self.receive(second))
            self.assertEqual(row, (await self.api.get("/api/ai/latest")).json())
            self.assertEqual(row["status"], "completed")
            self.assertEqual(await asyncio.to_thread(worker.run_once, at(315)), 0)
            with closing(db.reader()) as reader:
                window = aggregate_window(reader, START, END, now=END)
            self.assertFalse(await asyncio.to_thread(db.save, window, model_id="retry", error="retry"))
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(first.recv(), 0.15)

    async def test_rollback_sends_nothing_and_retry_delivers_once(self):
        class FailedCommit(sqlite3.Connection):
            def __exit__(self, *args):
                if self.in_transaction:
                    self.rollback()
                    raise sqlite3.OperationalError("commit failed")
                return super().__exit__(*args)

        async with self.server() as app, self.browser() as client:
            worker = app.state.ai_worker
            with patch.object(worker.database, "_writer", side_effect=lambda: sqlite3.connect(
                self.path, factory=FailedCommit
            )):
                with self.assertRaises(sqlite3.OperationalError):
                    await asyncio.to_thread(worker.run_once, at(315))
            self.assertEqual((await self.api.get("/api/ai/history")).json(), [])
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(client.recv(), 0.15)
            self.assertEqual(await asyncio.to_thread(worker.run_once, at(320)), 1)
            self.assertEqual(await self.receive(client), (await self.api.get("/api/ai/latest")).json())

    async def test_error_skipped_and_reconnect_history(self):
        async with self.server() as app:
            worker = app.state.ai_worker
            async with self.browser() as client:
                with patch.object(predict, "predict", side_effect=ValueError("inference failed")):
                    with self.assertLogs("phase2.backend.ai_worker", level="ERROR"):
                        await asyncio.to_thread(worker.run_once, at(615))
                error, skipped = await self.receive(client), await self.receive(client)
                self.assertEqual([error["status"], skipped["status"]], ["error", "skipped"])
                for result in (error, skipped):
                    self.assertTrue(result["reason"])
                    self.assertIsNone(result["classification"])
                    self.assertIsNone(result["anomaly_score"])
                self.assertEqual((await self.api.get("/api/ai/latest")).json(), skipped)
            async with asyncio.timeout(3):
                while app.state.ai_stream.clients:
                    await asyncio.sleep(0.01)
            await asyncio.to_thread(worker.run_once, at(915))
            async with self.browser() as client:
                history = (await self.api.get("/api/ai/history?limit=3")).json()
                self.assertEqual(history[1:], [skipped, error])
                self.assertEqual(history[0]["window_end"], at(900).isoformat())
                await asyncio.to_thread(worker.run_once, at(1215))
                self.assertEqual((await self.receive(client))["window_end"], at(1200).isoformat())

    async def test_model_outage_leaves_live_sensor_dashboard_operational(self):
        with patch.object(predict, "load_model", side_effect=FileNotFoundError("model missing")):
            with self.assertLogs("phase2.backend.ai_worker", level="ERROR"):
                async with self.server() as app, self.browser() as ai, self.browser("/ws/readings") as live:
                    status = (await self.api.get("/api/ai/status")).json()
                    self.assertEqual(status["model_status"], "unavailable")
                    self.assertFalse(status["model_available"])
                    self.assertTrue(status["worker_running"])
                    await asyncio.to_thread(app.state.ai_worker.run_once, at(315))
                    failed = await self.receive(ai)
                    self.assertEqual(failed["status"], "error")
                    self.assertIsNone(failed["classification"])
                    self.assertEqual(failed, (await self.api.get("/api/ai/latest")).json())
                    payload = json.dumps(unavailable(at(320).isoformat())).encode()
                    self.mqtt.return_value.on_message(None, None, SimpleNamespace(topic=TOPIC, payload=payload))
                    reading = await self.receive(live)
                    self.assertEqual(reading, (await self.api.get("/api/readings/latest")).json())
                    self.assertEqual((await self.api.get("/")).status_code, 200)
                    self.assertEqual((await self.api.get("/api/health")).status_code, 200)
                    with self.assertRaises(TimeoutError):
                        await asyncio.wait_for(ai.recv(), 0.1)
