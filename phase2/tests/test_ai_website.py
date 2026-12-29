"""Browser tests against real FastAPI sockets, isolated SQLite and the trusted model.

Run with Playwright for Python and Chrome or Playwright Chromium installed.
The Pi does not need a browser or Playwright to serve the dashboard.
"""

import asyncio
import json
import shutil
import socket
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import uvicorn

from phase2.ai.aggregation import Quality, WindowResult
from phase2.ai.predict import load_model, predict
from phase2.ai.preprocessing import Features, INTERVAL
from phase2.backend.main import create_app
from phase2.backend.mqtt_subscriber import TOPIC
from phase2.tests.test_backend import unavailable

try:
    from playwright.async_api import async_playwright, expect
except ImportError:
    async_playwright = None


# Two previously validated Pi windows. Test time is controlled only inside Chrome.
NORMAL = datetime(2026, 12, 29, 1, 30, tzinfo=timezone.utc)
ANOMALY = datetime(2026, 12, 29, 2, 10, tzinfo=timezone.utc)
INPUTS = {NORMAL: Features(20.8, 47.0, 0), ANOMALY: Features(20.6, 48.0, 1)}


@unittest.skipUnless(async_playwright, "Optional browser tests require Playwright and Chrome")
class DashboardBrowserCase(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = load_model()

    async def asyncSetUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.mqtt = self.enterContext(patch("phase2.backend.mqtt_subscriber.mqtt.Client"))()
        # Drive commits explicitly so real wall-clock recovery cannot add unrelated rows.
        self.enterContext(patch("phase2.backend.ai_worker.AIWorker.run_once", return_value=0))
        self.app = create_app(Path(tmp) / "browser.db")
        listener = self.enterContext(closing(socket.socket()))
        listener.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        config = uvicorn.Config(self.app, ws="websockets-sansio", log_level="error",
                                log_config=None, access_log=False)
        self.server = uvicorn.Server(config)
        self.task = asyncio.create_task(self.server.serve(sockets=[listener]))
        self.addAsyncCleanup(self.shutdown)
        async with asyncio.timeout(10):
            while not self.server.started or self.app.state.ai_worker.model_status != "available":
                if self.task.done():
                    self.task.result()
                    self.fail("Server failed to start")
                await asyncio.sleep(0.02)
        self.db = self.app.state.ai_worker.database
        pw = await self.enterAsyncContext(async_playwright())
        installed = Path("C:/Program Files/Google/Chrome/Application/chrome.exe").is_file()
        channel = "chrome" if installed or shutil.which("google-chrome") else None
        browser = await pw.chromium.launch(channel=channel, headless=True)
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page(timezone_id="UTC", locale="en-US")
        self.errors = []
        self.page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        self.label = self.page.locator("#ai-label")
        self.rows = self.page.locator("#ai-rows tr")

    async def shutdown(self):
        self.server.should_exit = True
        await asyncio.wait_for(self.task, 8)

    async def asyncTearDown(self):
        self.assertEqual(self.errors, [])

    async def open_dashboard(self, start=ANOMALY):
        await self.page.clock.set_fixed_time(start + INTERVAL + timedelta(seconds=20))
        await self.page.goto(self.url)
        await expect(self.page.locator("#ai-connection")).to_have_text("AI connected")

    async def save(self, start, status="completed"):
        features = INPUTS.get(start)
        skipped = status == "skipped"
        reason = "Insufficient PIR coverage" if skipped else None
        quality = Quality(150, 150, 2.00104, start + INTERVAL - timedelta(seconds=0.40592), 0.40592)
        if skipped:
            quality = Quality(0, 0, 300, None, None)
        window = WindowResult(start, start + INTERVAL, "skipped" if skipped else "ready",
                              reason, None if skipped else features, quality)
        fields = {}
        if status == "completed":
            result = predict(self.model, **features._asdict())
            fields = dict(classification=result["label"], anomaly_score=result["anomaly_score"])
        elif status == "error":
            fields = dict(error="Inference failed")
        return await asyncio.to_thread(self.db.save, window, model_id="browser-test", **fields)


class AIWebsiteTests(DashboardBrowserCase):
    async def test_normal_and_sensor_dashboard_work_together(self):
        await self.save(NORMAL)
        await self.open_dashboard(NORMAL)
        await expect(self.label).to_have_text("Normal")
        await expect(self.page.locator("#ai-score")).to_have_text("-0.142812")
        await expect(self.page.locator("#ai-temp")).to_have_text("20.8 °C")
        await expect(self.page.locator("#ai-rh")).to_have_text("47%")
        await expect(self.page.locator("#ai-motion")).to_contain_text("0")
        await expect(self.page.locator("#ai-quality")).to_contain_text("PIR coverage 100%")
        await expect(self.page.locator("#ai-created")).to_contain_text("Recorded")
        await expect(self.page.locator(".card")).to_have_count(4)
        await expect(self.page.locator(".chart")).to_have_count(4)
        for second in (20, 22):
            when = NORMAL + INTERVAL + timedelta(seconds=second)
            payload = json.dumps(unavailable(when.isoformat())).encode()
            self.mqtt.on_message(None, None, SimpleNamespace(topic=TOPIC, payload=payload))
            await expect(self.page.locator("#last")).to_have_attribute(
                "datetime", when.isoformat(timespec="microseconds"))
        await expect(self.page.locator("#connection")).to_have_text("Live")
        await expect(self.label).to_have_text("Normal")

    async def test_live_anomaly_then_skipped_and_error(self):
        await self.open_dashboard()
        await expect(self.label).to_have_text("Collecting data")
        self.assertTrue(await self.save(ANOMALY))
        await expect(self.label).to_have_text("Anomaly")
        await expect(self.page.locator("#ai-score")).to_have_text("+0.005803")
        await expect(self.page.locator("#ai-motion")).to_contain_text("1")
        await self.page.locator("#ai-zone").click()
        await expect(self.page.locator("#ai-window")).to_contain_text("02:10–02:15")
        for n, state, label, reason in [(1, "skipped", "Insufficient data", "Insufficient PIR"),
                                        (2, "error", "AI error", "Inference failed")]:
            start = ANOMALY + n * INTERVAL
            await self.page.clock.set_fixed_time(start + INTERVAL + timedelta(seconds=20))
            await self.save(start, state)
            await expect(self.label).to_have_text(label)
            await expect(self.page.locator("#ai-score")).to_have_text("—")
            await expect(self.page.locator("#ai-explanation")).to_contain_text(reason)
        await self.page.locator("#ai-archive summary").click()
        await expect(self.rows).to_have_count(3)
        await expect(self.rows.first).to_contain_text("Inference failed")
        await self.page.locator("#ai-filter").check()
        await expect(self.rows).to_have_count(1)
        await expect(self.rows.first).to_contain_text("Anomaly")
        await expect(self.label).to_have_text("AI error")

    async def test_recovery_anomaly_is_historical_and_layout_adapts(self):
        await self.save(ANOMALY)
        await self.open_dashboard(ANOMALY + 3 * INTERVAL)
        await expect(self.page.locator("#ai-count")).to_have_text("1 historical anomaly")
        await expect(self.label).to_have_text("Collecting data")
        await expect(self.page.locator("#ai-score")).to_have_text("—")
        await self.page.locator("#ai-archive summary").click()
        await self.page.locator("#theme").click()
        await expect(self.page.locator("html")).to_have_attribute("data-theme", "dark")
        for width in (1280, 800, 390, 320):
            await self.page.set_viewport_size({"width": width, "height": 850})
            await expect(self.rows.first.locator("td").nth(1)).to_be_visible()
            self.assertTrue(await self.page.evaluate(
                "document.documentElement.scrollWidth <= document.documentElement.clientWidth"))

    async def test_reconnect_backfills_missed_commit_once(self):
        await self.save(NORMAL)
        await self.open_dashboard()
        await expect(self.rows).to_have_count(1)
        stream = self.app.state.ai_stream
        stream._finish(next(iter(stream.clients)), 1013)
        await expect(self.page.locator("#ai-connection")).to_have_text("AI reconnecting")
        await expect(self.label).to_have_text("AI unavailable")
        async with self.page.expect_response("**/api/ai/history?limit=50"):
            await self.save(ANOMALY)
            self.assertFalse(await self.save(ANOMALY))
        await expect(self.label).to_have_text("Anomaly")
        await expect(self.rows).to_have_count(2)
        await expect(self.page.locator("#ai-count")).to_have_text("1 historical anomaly")
        self.assertEqual(len(self.app.state.stream.clients), 1)

    async def test_expiry_without_a_new_websocket_message(self):
        await self.save(ANOMALY)
        due = ANOMALY + 2 * INTERVAL + timedelta(seconds=15)
        await self.page.clock.set_fixed_time(due - timedelta(seconds=1))
        await self.page.goto(self.url)
        await expect(self.label).to_have_text("Anomaly")
        await self.page.clock.set_fixed_time(due)
        await expect(self.label).to_have_text("Collecting data")
        await expect(self.page.locator("#ai-score")).to_have_text("—")
        await expect(self.rows).to_have_count(1)

    async def test_anomaly_outside_initial_fifty_is_retrievable(self):
        await self.save(ANOMALY)
        for index in range(1, 51):
            await self.save(ANOMALY + index * INTERVAL, "skipped")
        await self.open_dashboard(ANOMALY + 50 * INTERVAL)
        await expect(self.label).to_have_text("Insufficient data")
        await self.page.locator("#ai-archive summary").click()
        await expect(self.rows).to_have_count(50)
        await self.page.locator("#ai-filter").check()
        await expect(self.rows).to_have_count(0)
        await self.page.locator("#ai-more").click()
        await expect(self.rows).to_have_count(1)
        await expect(self.rows.first).to_contain_text("02:10–02:15")
        await expect(self.label).to_have_text("Insufficient data")

    async def test_unavailable_worker_or_model_suppresses_stored_anomaly(self):
        await self.save(ANOMALY)
        worker = self.app.state.ai_worker
        worker.model_status = "unavailable"
        await self.open_dashboard()
        await expect(self.label).to_have_text("AI unavailable")
        await expect(self.page.locator("#ai-model")).to_have_text("Model unavailable")
        worker.model_status = "available"
        worker.retrying.set()
        await self.page.reload()
        await expect(self.page.locator("#ai-worker")).to_have_text("Worker retrying")
        await expect(self.label).to_have_text("AI unavailable")
        await expect(self.page.locator("#ai-score")).to_have_text("—")
        await expect(self.rows).to_have_count(1)

    async def test_status_failure_and_retry(self):
        await self.save(ANOMALY)
        await self.page.route("**/api/ai/status", lambda route: route.fulfill(status=503))
        await self.open_dashboard()
        await expect(self.label).to_have_text("AI unavailable")
        await expect(self.page.locator("#ai-notice")).to_be_visible()
        await self.page.unroute("**/api/ai/status")
        await self.page.locator("#ai-notice button").click()
        await expect(self.label).to_have_text("Anomaly")
        await expect(self.rows).to_have_count(1)
