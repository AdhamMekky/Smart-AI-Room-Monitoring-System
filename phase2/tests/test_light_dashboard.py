"""Loopback integration checks with temporary SQLite, a controlled LDR clock and mocked Paho."""

import asyncio
import json
import shutil
import socket
import sqlite3
import tempfile
import threading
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
from phase2.tests.test_light_rules import at, reading

try:
    from playwright.async_api import async_playwright, expect
except ImportError:
    async_playwright = None


class LightDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "light.db"
        self.now = at(-2)
        self.enterContext(patch("phase2.backend.light_monitor.utc_now", side_effect=lambda: self.now))
        self.client = self.enterContext(patch("phase2.backend.mqtt_subscriber.mqtt.Client"))()
        self.app = create_app(self.path)
        listener = self.enterContext(closing(socket.socket()))
        listener.bind(("127.0.0.1", 0))
        host = f"127.0.0.1:{listener.getsockname()[1]}"
        self.url = f"http://{host}"
        self.ws = f"ws://{host}/ws/light"
        config = uvicorn.Config(self.app, ws="websockets-sansio", log_config=None,
                                log_level="error", access_log=False)
        self.server = uvicorn.Server(config)
        self.task = asyncio.create_task(self.server.serve(sockets=[listener]))
        self.addAsyncCleanup(self.shutdown)
        async with asyncio.timeout(8):
            while not self.server.started:
                if self.task.done():
                    self.task.result()
                    self.fail("Uvicorn failed to start")
                await asyncio.sleep(0.01)
        self.monitor = self.app.state.light
        self.api = await self.enterAsyncContext(httpx.AsyncClient(base_url=self.url, trust_env=False))

    async def shutdown(self):
        self.server.should_exit = True
        await asyncio.wait_for(self.task, 8)
        self.assertFalse(self.app.state.light.is_alive())

    def send(self, second, adc):
        self.now = at(second)
        body = reading(second, adc).model_dump_json().encode()
        self.client.on_message(None, None, SimpleNamespace(payload=body, topic=TOPIC))

    async def flush(self):
        async with asyncio.timeout(4):
            while self.app.state.subscriber.pending.unfinished_tasks or self.monitor.pending.unfinished_tasks:
                await asyncio.sleep(0.005)

    async def hold(self, start, end, adc):
        for second in range(start, end+1, 2):
            self.send(second, adc)
            await self.flush()

    async def receive(self, ws):
        return json.loads(await asyncio.wait_for(ws.recv(), 3))

    async def test_rest_events_two_clients_and_no_replay(self):
        self.assertEqual((await self.api.get("/api/light/status")).json()["state"], "sensor_unavailable")
        for value in ("0", "501", "invalid"):
            self.assertEqual((await self.api.get("/api/light/history?limit=" + value)).status_code, 422)
        async with connect(self.ws,proxy=None) as first, connect(self.ws,proxy=None) as second:
            await self.hold(0,18,400)
            pending = await self.receive(first)
            self.assertEqual(pending["state"], "dark_pending")
            self.assertEqual(pending, await self.receive(second))
            self.send(18,400)
            await self.flush()
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(first.recv(), 0.15)
            await self.hold(20,22,400)
            activated = await self.receive(first)
            self.assertEqual(activated, await self.receive(second))
            self.assertEqual(activated["event"]["event_type"], "activated")
            self.assertEqual(activated["state"], "too_dark")
            await self.hold(24,34,470)
            self.assertEqual((await self.receive(first))["recovery_since"], at(24).isoformat())
            resolved = await self.receive(first)
            self.assertEqual(resolved["state"], "normal")
            self.assertEqual(resolved["event"]["event_type"], "recovered")
            rows = (await self.api.get("/api/light/history?limit=50")).json()
            self.assertEqual(rows, [resolved["event"],activated["event"]])
            self.assertEqual((await self.api.get("/api/light/history?limit=1")).json(), rows[:1])
            self.assertEqual((await self.api.get("/api/readings/latest")).json()["light"], 470)
            self.assertEqual((await self.api.get("/api/ai/status")).status_code, 200)

    async def test_disconnect_reconnect_and_publication_silence(self):
        await self.hold(0,18,920)
        self.now = at(19)
        self.client.on_disconnect(None,None,None,SimpleNamespace(is_failure=False),None)
        self.client.subscribe.return_value = (0, 1)
        await self.flush()
        self.assertEqual(self.monitor.status()["state"], "sensor_unavailable")
        self.client.on_connect(self.client,None,None,SimpleNamespace(is_failure=False),None)
        await self.hold(20,38,920)
        self.assertEqual(self.monitor.status()["state"], "bright_pending")
        self.assertEqual(self.monitor.status()["pending_since"], at(20).isoformat())
        self.now = at(43)
        async with asyncio.timeout(2):
            while self.monitor.status()["sensor_available"]:
                await asyncio.sleep(0.02)
        self.assertEqual((await self.api.get("/api/light/history")).json(), [])

    async def test_no_publication_before_transaction_commit(self):
        entered, release = threading.Event(), threading.Event()

        class Pause(sqlite3.Connection):
            def __exit__(self, *args):
                entered.set()
                if not release.wait(4):
                    raise TimeoutError("Test did not release commit")
                return super().__exit__(*args)

        def writer():
            db = sqlite3.connect(self.path, factory=Pause)
            db.row_factory = sqlite3.Row
            return db

        await self.hold(0,18,1014)
        async with connect(self.ws,proxy=None) as ws:
            with patch.object(self.monitor.rules.database, "_connect", side_effect=writer):
                try:
                    self.send(20,1014)
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    self.assertEqual((await self.api.get("/api/light/history")).json(), [])
                    self.assertEqual(self.monitor.status()["state"], "bright_pending")
                    with self.assertRaises(TimeoutError):
                        await asyncio.wait_for(ws.recv(), 0.15)
                finally:
                    release.set()
                saved = await self.receive(ws)
                self.assertEqual(saved["state"], "too_bright")
                self.assertEqual((await self.api.get("/api/light/history")).json(), [saved["event"]])

    async def test_write_failure_does_not_announce_a_false_alert(self):
        await self.hold(0,18,100)
        async with connect(self.ws,proxy=None) as ws:
            with patch.object(self.monitor.rules.database, "append", side_effect=sqlite3.OperationalError("locked")):
                with self.assertLogs("phase2.backend.light_monitor", level="ERROR"):
                    await self.hold(20,20,100)
                    message = await self.receive(ws)
            self.assertIsNone(message["event"])
            self.assertEqual(message["state"], "sensor_unavailable")
            self.assertEqual((await self.api.get("/api/light/history")).json(), [])
            await self.hold(22,42,100)
            self.assertEqual(self.monitor.status()["state"], "too_dark")

    @unittest.skipUnless(async_playwright, "Browser check requires Playwright")
    async def test_live_dashboard_alert_recovery_history_and_reconnect(self):
        pw = await self.enterAsyncContext(async_playwright())
        installed = Path("C:/Program Files/Google/Chrome/Application/chrome.exe").is_file()
        channel = "chrome" if installed or shutil.which("google-chrome") else None
        browser = await pw.chromium.launch(channel=channel, headless=True)
        self.addAsyncCleanup(browser.close)
        page = await browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(self.url)
        label = page.locator("#light-label")
        await expect(label).to_have_text("Sensor Unavailable")
        await self.hold(0,0,783)
        await expect(label).to_have_text("Normal Lighting")
        await expect(page.locator("#light-adc")).to_have_text("783 ADC")
        await self.hold(2,20,98)
        await expect(label).to_have_text("Darkness Pending")
        await expect(page.locator("#light-progress")).to_contain_text("18 / 20 s")
        await self.hold(22,22,98)
        await expect(label).to_have_text("Too Dark — Alert")
        await expect(page.locator("#light-detected")).to_contain_text("Detected")
        await self.hold(24,34,784)
        await expect(label).to_have_text("Normal Lighting")
        await self.hold(36,54,1014)
        await expect(label).to_have_text("Excessive Brightness Pending")
        await self.hold(56,56,1014)
        await expect(label).to_have_text("Too Bright — Alert")
        stream = self.app.state.light_stream
        stream._finish(next(iter(stream.clients)), 1013)
        await expect(page.locator("#light-feed")).to_have_text("Reconnecting")
        await self.hold(58,68,783)
        await expect(label).to_have_text("Normal Lighting")
        await page.locator("#light-archive summary").click()
        await expect(page.locator("#light-rows tr")).to_have_count(4)
        await expect(page.locator("#light-rows tr").first).to_contain_text("Recovered")
        await expect(page.locator("#light-recovered")).to_contain_text("Last recovery")
        await expect(page.locator(".card.light .value")).to_contain_text("783")
        await expect(page.locator("#ai-connection")).to_have_text("AI connected")
        await expect(page.locator(".chart")).to_have_count(4)
        await page.locator("#theme").click()
        for width in (1280, 880, 390, 320):
            await page.set_viewport_size({"width":width,"height":950})
            self.assertTrue(await page.evaluate(
                "document.documentElement.scrollWidth <= document.documentElement.clientWidth"))
        self.assertEqual(errors, [])
