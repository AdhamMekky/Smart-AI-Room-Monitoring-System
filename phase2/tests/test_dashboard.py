"""Exercise real Uvicorn HTTP/WebSocket sockets with isolated SQLite and mocked MQTT."""
import asyncio
import json
import socket
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import uvicorn
from websockets.asyncio.client import connect

from phase2.backend.main import create_app
from phase2.backend.mqtt_subscriber import TOPIC
from phase2.backend.schemas import Reading
from phase2.tests.test_backend import unavailable


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        self.mqtt = self.enterContext(patch("phase2.backend.mqtt_subscriber.mqtt.Client"))
        self.app = create_app(self.path)
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        host = f"127.0.0.1:{listener.getsockname()[1]}"
        self.url = f"ws://{host}/ws/readings"
        config = uvicorn.Config(self.app, ws="websockets-sansio", log_level="error",
                                log_config=None, access_log=False)
        self.server = uvicorn.Server(config)
        self.task = asyncio.create_task(self.server.serve(sockets=[listener]))
        self.addAsyncCleanup(self.stop_server)
        async with asyncio.timeout(5):
            while not self.server.started:
                if self.task.done():
                    self.task.result()
                    self.fail("Uvicorn did not start")
                await asyncio.sleep(0.01)
        self.api = await self.enterAsyncContext(httpx.AsyncClient(
            base_url=f"http://{host}", trust_env=False
        ))
        self.stream = self.app.state.stream

    async def stop_server(self):
        self.server.should_exit = True
        await asyncio.wait_for(self.task, timeout=5)

    def browser(self):
        return connect(self.url, open_timeout=3, close_timeout=2, proxy=None)

    async def wait_clients(self, count):
        async with asyncio.timeout(3):
            while len(self.stream.clients) != count:
                await asyncio.sleep(0.01)

    def deliver(self, data):
        body = json.dumps(data).encode()
        self.mqtt.return_value.on_message(None, None, SimpleNamespace(topic=TOPIC, payload=body))

    async def receive(self, ws):
        return json.loads(await asyncio.wait_for(ws.recv(), timeout=3))

    async def test_page_and_offline_assets(self):
        page = await self.api.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Room overview", page.text)
        for asset in ("dashboard.css", "dashboard.js", "charts.js", "room.svg", "study.svg"):
            response = await self.api.get("/assets/" + asset)
            self.assertEqual(response.status_code, 200)
            self.assertGreater(len(response.content), 100)
        self.assertEqual((await self.api.get("/assets/../main.py")).status_code, 404)
        self.assertEqual((await self.api.get("/api/readings/latest")).status_code, 404)

    async def test_two_browsers_receive_committed_snapshot_and_disconnect(self):
        async with self.browser() as first, self.browser() as second:
            await self.wait_clients(2)
            self.mqtt.assert_called_once()
            self.deliver(unavailable())
            a, b = await asyncio.gather(self.receive(first), self.receive(second))
            self.assertEqual(a, b)
            self.assertIsNone(a["motion"])
            self.assertEqual(a["sensors"]["pir"]["status"], "warming_up")
            self.assertEqual((await self.api.get("/api/readings/latest")).json(), a)
            self.assertEqual((await self.api.get("/api/readings/history?limit=1")).json(), [a])
            await first.close()
            await self.wait_clients(1)
            self.deliver(unavailable("2023-11-29T21:20:00Z"))
            self.assertNotEqual((await self.receive(second))["timestamp"], a["timestamp"])
        await self.wait_clients(0)

    async def test_suppress_replays_and_reconnect_backfill(self):
        async with self.browser() as ws:
            self.deliver(unavailable())
            first = await self.receive(ws)
            self.deliver(unavailable())
            self.deliver(unavailable("2023-11-29T21:20:00Z"))
            second = await self.receive(ws)
            self.assertNotEqual(first, second)
        await self.wait_clients(0)
        self.deliver(unavailable("2023-11-29T21:25:00Z"))
        async with asyncio.timeout(3):
            while self.app.state.subscriber.pending.unfinished_tasks:
                await asyncio.sleep(0.01)
        async with self.browser() as ws:
            history = (await self.api.get("/api/readings/history")).json()
            self.assertEqual(len(history), 3)
            self.assertEqual(history[1:], [second, first])
            self.deliver(unavailable("2023-11-29T21:30:00Z"))
            self.assertIn("21:30", (await self.receive(ws))["timestamp"])
        self.mqtt.assert_called_once()

    async def test_no_broadcast_until_sqlite_commit(self):
        async with self.browser() as ws:
            with closing(sqlite3.connect(self.path)) as db:
                db.execute("BEGIN IMMEDIATE")
                self.deliver(unavailable())
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(ws.recv(), timeout=0.2)
                self.assertEqual((await self.api.get("/api/readings/history")).json(), [])
            saved = await self.receive(ws)
            self.assertEqual((await self.api.get("/api/readings/latest")).json(), saved)

    async def test_slow_and_idle_clients_close(self):
        # Hold the transport open without consuming its application queue.
        blocked = asyncio.Event()
        class SlowSocket:
            async def accept(self):
                pass

            async def send_json(self, data):
                await blocked.wait()

            async def receive(self):
                await asyncio.Future()

            async def close(self, code):
                self.code = code

        slow = SlowSocket()
        task = asyncio.create_task(self.stream.serve(slow))
        try:
            await self.wait_clients(1)
            row = Reading.model_validate_json(json.dumps(unavailable()))
            for _ in range(10):
                self.stream.saved(row)
            await self.wait_clients(0)
            blocked.set()
            await asyncio.wait_for(task, timeout=2)
            self.assertEqual(slow.code, 1013)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self.browser() as ws:
            await self.wait_clients(1)
            self.stream.close()
            await asyncio.wait_for(ws.wait_closed(), timeout=2)
            self.assertEqual(ws.close_code, 1001)
        await self.wait_clients(0)
