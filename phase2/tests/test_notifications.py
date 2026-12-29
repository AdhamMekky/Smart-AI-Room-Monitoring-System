"""Exercise the dashboard, committed events and browser Web Audio on loopback only."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from phase2.ai.preprocessing import INTERVAL
from phase2.backend.mqtt_subscriber import TOPIC
from phase2.tests.test_ai_website import ANOMALY, NORMAL, DashboardBrowserCase
from phase2.tests.test_light_rules import at, reading

try:
    from playwright.async_api import expect
except ImportError:
    pass  # The shared browser fixture skips this suite without Playwright.


class NotificationTests(DashboardBrowserCase):
    async def asyncSetUp(self):
        self.now = at(-2)
        self.enterContext(patch("phase2.backend.light_monitor.utc_now", side_effect=lambda: self.now))
        await super().asyncSetUp()
        self.sound = self.page.locator("#alert-sound")
        self.toasts = self.page.locator("#notifications .toast")
        # Observe real Web Audio scheduling, including gain ramps and cancellation.
        await self.page.add_init_script("""
          window.notes = [];
          window.contexts = [];
          window.envelopes = [];
          const createGain = AudioContext.prototype.createGain;
          AudioContext.prototype.createGain = function () {
            const node = createGain.call(this);
            const envelope = [];
            window.envelopes.push(envelope);
            for (const method of ["setValueAtTime", "linearRampToValueAtTime"]) {
              const original = node.gain[method];
              node.gain[method] = function (value, time) {
                envelope.push({method, value, time});
                return original.call(this, value, time);
              };
            }
            return node;
          };
          const start = OscillatorNode.prototype.start, stop = OscillatorNode.prototype.stop;
          OscillatorNode.prototype.start = function (time) {
            if (!window.contexts.includes(this.context)) window.contexts.push(this.context);
            window.notes.push({start: time, type: this.type, context: window.contexts.indexOf(this.context)});
            return start.call(this, time);
          };
          OscillatorNode.prototype.stop = function (time) {
            window.notes.at(-1).stop = time;
            return stop.call(this, time);
          };
        """)

    async def open(self, window=ANOMALY):
        await self.open_dashboard(window)
        await expect(self.page.locator("#light-feed")).to_have_text("Rules connected")
        await expect(self.page.locator("#ai-worker")).to_have_text("Worker running")

    async def enable(self):
        await self.sound.click()
        await expect(self.sound).to_have_attribute("aria-pressed", "true")
        await expect(self.sound).to_have_accessible_name("Mute Alert Sound")

    async def notes(self, count):
        notes, envelopes = await self.page.evaluate("[window.notes, window.envelopes]")
        self.assertEqual(len(notes), 3 * count)
        self.assertEqual(len(envelopes), len(notes))
        for i, (note, envelope) in enumerate(zip(notes, envelopes)):
            self.assertEqual(note["type"], "sine")
            self.assertAlmostEqual(note["stop"] - note["start"], 0.6)
            if i % 3:
                self.assertAlmostEqual(note["start"] - notes[i-1]["stop"], 0.3)
            elif i and note["context"] == notes[i-1]["context"]:
                self.assertGreaterEqual(note["start"], notes[i-1]["stop"])
            if i % 3 == 2:
                self.assertAlmostEqual(note["stop"] - notes[i-2]["start"], 2.4)
            self.assertEqual(envelope[0]["value"], 0)
            self.assertAlmostEqual(envelope[0]["time"], note["start"])
            self.assertEqual(envelope[1]["method"], "linearRampToValueAtTime")
            self.assertGreater(envelope[1]["value"], 0)
            self.assertGreater(envelope[1]["time"], note["start"])
            self.assertEqual(envelope[-1]["method"], "linearRampToValueAtTime")
            self.assertEqual(envelope[-1]["value"], 0)
            self.assertAlmostEqual(envelope[-1]["time"], note["stop"])

    async def light(self, start, end, adc):
        # Existing rule fixtures go through Paho's callback, both SQLite commits
        # and the real live stream. No production sensor or database is contacted.
        for second in range(start, end + 1, 2):
            self.now = at(second)
            payload = reading(second, adc).model_dump_json().encode()
            self.mqtt.on_message(None, None, SimpleNamespace(topic=TOPIC, payload=payload))
            async with asyncio.timeout(3):
                while (self.app.state.subscriber.pending.unfinished_tasks or
                       self.app.state.light.pending.unfinished_tasks):
                    await asyncio.sleep(0.005)

    async def test_ai_anomaly_once_dismiss_and_replay(self):
        await self.open()
        await self.enable()
        await self.save(ANOMALY)
        await expect(self.toasts).to_have_count(1)
        await expect(self.toasts).to_contain_text("AI Anomaly Detected")
        await expect(self.toasts.locator("time")).to_have_attribute("datetime", self.db.latest()["created_at"])
        await self.notes(1)
        await self.toasts.locator("button").click()
        await expect(self.toasts).to_have_count(0)
        self.app.state.ai_stream.saved(self.db.latest())
        await self.page.wait_for_timeout(200)
        await expect(self.toasts).to_have_count(0)
        await self.notes(1)

    async def test_normal_skipped_and_failed_are_silent(self):
        await self.open(NORMAL)
        await self.enable()
        for i, (status, label) in enumerate([("completed","Normal"), ("skipped","Insufficient data"),
                                             ("error","AI error")]):
            start = NORMAL + i * INTERVAL
            await self.page.clock.set_fixed_time(start + INTERVAL + timedelta(seconds=20))
            await self.save(start, status)
            await expect(self.label).to_have_text(label)
            await expect(self.toasts).to_have_count(0)
        await self.notes(0)

    async def test_light_activation_recovery_brightness_and_duplicate(self):
        await self.open()
        await self.enable()
        await self.light(0, 18, 98)
        await expect(self.page.locator("#light-label")).to_have_text("Darkness Pending")
        await expect(self.toasts).to_have_count(0)
        await self.light(20, 24, 98)
        await expect(self.toasts).to_have_count(1)
        await expect(self.toasts.first).to_contain_text("Unexpected Darkness")
        await expect(self.toasts.first).to_contain_text("400 ADC")
        await self.notes(1)
        stream = self.app.state.light_stream
        monitor = self.app.state.light
        event = monitor.rules.database.history(1)[0]
        stream.saved({**monitor.status(), "event":event})
        await self.light(26, 36, 783)
        await expect(self.toasts).to_have_count(2)
        await expect(self.toasts.first).to_contain_text("Lighting Alert Cleared")
        await self.notes(1)
        await self.light(38, 58, 1014)
        await expect(self.toasts).to_have_count(3)
        await expect(self.toasts.first).to_contain_text("Excessive Brightness")
        await self.notes(2)
        await self.light(60, 70, 780)
        await expect(self.toasts).to_have_count(4)
        await self.notes(2)
        await expect(self.page.locator(".card.light .value")).to_contain_text("780")
        await expect(self.page.locator(".chart")).to_have_count(4)
        await self.page.locator("#theme").click()
        for width in (1280, 1050, 880, 390, 320):
            await self.page.set_viewport_size({"width":width, "height":480 if width <= 390 else 800})
            await expect(self.sound).to_be_visible()
            self.assertTrue(await self.page.evaluate(
                "document.documentElement.scrollWidth <= document.documentElement.clientWidth"))
        await self.toasts.last.locator("button").scroll_into_view_if_needed()
        await expect(self.toasts.last.locator("button")).to_be_in_viewport()

    async def test_default_muted_and_explicit_mute(self):
        await self.open()
        await expect(self.sound).to_have_attribute("aria-pressed", "false")
        await self.sound.evaluate("el => el.click()")  # Scripted click is not a user gesture.
        await expect(self.sound).to_have_attribute("aria-pressed", "false")
        await self.save(ANOMALY)
        await expect(self.toasts).to_have_count(1)
        await self.notes(0)
        await self.enable()
        await self.sound.click()
        await expect(self.sound).to_have_attribute("aria-pressed", "false")
        await self.light(0, 20, 1013)
        await expect(self.toasts).to_have_count(2)
        await self.notes(0)

    async def test_mute_stops_active_beep_and_cancels_scheduled_beeps(self):
        await self.open()
        await self.enable()
        await self.save(ANOMALY)
        await self.page.wait_for_function(
            "window.notes.length === 3 && window.contexts[0].currentTime > window.notes[0].start")
        await self.sound.click()
        await expect(self.sound).to_have_attribute("aria-pressed", "false")
        await self.page.wait_for_function("window.contexts[0].state === 'closed'")
        self.assertTrue(await self.page.evaluate("window.contexts[0].currentTime < window.notes[0].stop"))
        await self.enable()
        await self.light(0, 20, 98)
        await expect(self.toasts).to_have_count(2)
        await self.notes(2)
        # A new context must not inherit the muted pattern's remaining schedule.
        self.assertTrue(await self.page.evaluate(
            "window.contexts.length === 2 && window.notes[3].start <= window.contexts[1].currentTime + 0.02"))

    async def test_reload_requires_gesture_and_never_replays(self):
        await self.open()
        await self.enable()
        await self.save(ANOMALY)
        await self.light(0, 20, 98)
        await expect(self.toasts).to_have_count(2)
        await self.notes(2)
        await self.page.reload()
        await expect(self.label).to_have_text("Anomaly")
        await expect(self.page.locator("#light-rows tr")).to_have_count(1)
        await expect(self.sound).to_have_attribute("aria-pressed", "false")
        await expect(self.toasts).to_have_count(0)
        await self.enable()
        self.app.state.ai_stream.saved(self.db.latest())
        monitor = self.app.state.light
        self.app.state.light_stream.saved({**monitor.status(), "event":monitor.rules.database.history(1)[0]})
        await self.page.wait_for_timeout(200)
        await expect(self.toasts).to_have_count(0)
        await self.notes(0)

    async def test_reconnect_rest_backfill_stays_quiet(self):
        await self.open()
        await self.enable()
        for stream in (self.app.state.ai_stream, self.app.state.light_stream):
            stream._finish(next(iter(stream.clients)), 1013)
        await expect(self.page.locator("#light-feed")).to_have_text("Reconnecting")
        await self.save(ANOMALY)
        await self.light(0, 20, 98)
        await expect(self.label).to_have_text("Anomaly")
        await expect(self.page.locator("#light-label")).to_have_text("Too Dark — Alert")
        await expect(self.toasts).to_have_count(0)
        await self.notes(0)
        await self.light(22, 32, 780)
        await expect(self.toasts).to_have_count(1)
        await self.notes(0)

    async def test_historical_ai_recovery_is_quiet(self):
        await self.open(ANOMALY + 2 * INTERVAL)
        await self.enable()
        await self.save(ANOMALY)
        await expect(self.rows).to_have_count(1)
        await expect(self.toasts).to_have_count(0)
        await self.notes(0)

    async def test_permission_denial_then_visual_only(self):
        await self.page.add_init_script("""
          AudioContext.prototype.resume = async () => {throw new DOMException("Denied","NotAllowedError")};
        """)
        await self.open()
        await self.sound.click()
        await expect(self.toasts.first).to_contain_text("Alert sound is off")
        await expect(self.sound).to_have_attribute("aria-pressed", "false")
        await self.save(ANOMALY)
        await expect(self.toasts.first).to_contain_text("AI Anomaly Detected")
        await self.notes(0)

    async def test_unsupported_audio_and_auto_dismiss(self):
        await self.page.add_init_script("window.AudioContext = window.webkitAudioContext = undefined")
        await self.open()
        await expect(self.sound).to_be_disabled()
        await self.save(ANOMALY)
        await expect(self.toasts).to_have_count(1)
        await expect(self.toasts).to_have_count(0, timeout=10500)
        await self.notes(0)
