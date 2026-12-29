"""Timestamp and SQLite checks with isolated boundary-value fixtures."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from phase2.backend.light_rules import LightConfig, LightRules
from phase2.backend.schemas import Reading
from phase2.database.database import Database
from phase2.database.light_database import LightDatabase
from phase2.tests.test_backend import unavailable


START = datetime(2026, 12, 29, 6, tzinfo=timezone.utc)


def at(seconds):
    return START + timedelta(seconds=seconds)


def reading(second, adc, *, age=0, status="ok"):
    data = unavailable(at(second).isoformat())
    data["sensors"]["ldr"] = dict(available=status == "ok", status=status,
                                  last_valid_at=at(second-age).isoformat() if age is not None else None)
    if status == "ok":
        data.update(light=adc, voltage=round(3.3 * adc / 1023, 3))
    return Reading.model_validate_json(json.dumps(data))


class LightRulesTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "light.db"
        self.sensors = Database(path)
        self.sensors.initialize()
        self.db = LightDatabase(path)
        self.db.initialize()
        self.rules = LightRules(LightConfig(), self.db)

    def feed(self, second, adc, **kwargs):
        self.rules.evaluate(reading(second, adc, **kwargs), at(second))
        return self.rules.status()["state"]

    def hold(self, start, end, adc):
        for second in range(start, end+1, 2):
            self.feed(second, adc)
        return self.rules.status()["state"]

    def test_normal_and_short_excursions(self):
        for second, value in enumerate((783, 401, 919)):
            self.assertEqual(self.feed(second, value), "normal")
        self.assertEqual(self.hold(4, 22, 98), "dark_pending")
        self.assertEqual(self.feed(24, 401), "normal")
        self.assertEqual(self.hold(26, 44, 1014), "bright_pending")
        self.assertEqual(self.feed(46, 919), "normal")
        self.assertEqual(self.db.history(), [])

    def test_exact_dark_boundary_hysteresis_and_recovery(self):
        self.assertEqual(self.hold(0, 18, 400), "dark_pending")
        self.assertEqual(self.feed(19.999, 400), "dark_pending")
        self.assertEqual(self.feed(20, 400), "too_dark")
        self.assertEqual(self.hold(22, 34, 469), "too_dark")
        self.assertEqual(self.hold(36, 44, 470), "too_dark")
        self.feed(46, 469)
        self.assertIsNone(self.rules.status()["recovery_since"])
        self.assertEqual(self.hold(48, 56, 470), "too_dark")
        self.assertEqual(self.feed(58, 470), "normal")
        events = self.db.history()
        self.assertEqual([e["event_type"] for e in events], ["recovered","activated"])
        self.assertEqual(events[0]["detected_at"], at(20).isoformat())
        self.assertEqual(events[0]["occurred_at"], at(58).isoformat())

    def test_exact_bright_boundary_hysteresis_and_recovery(self):
        self.assertEqual(self.hold(0, 18, 920), "bright_pending")
        self.assertEqual(self.feed(20, 920), "too_bright")
        self.assertEqual(self.hold(22, 34, 881), "too_bright")
        self.assertEqual(self.hold(36, 44, 880), "too_bright")
        self.assertEqual(self.feed(46, 880), "normal")
        self.assertEqual(self.rules.status()["last_recovery_at"], at(46).isoformat())

    def test_crossing_to_opposite_extreme_counts_continuous_samples(self):
        self.hold(0,20,89)
        self.assertEqual(self.hold(22,32,1016), "bright_pending")
        self.assertEqual(self.hold(34,42,1016), "too_bright")
        self.assertEqual(len(self.db.history()), 3)

    def test_missing_null_stale_future_and_invalid(self):
        self.hold(0,18,0)
        self.assertEqual(self.feed(20,None,status="error",age=None), "sensor_unavailable")
        self.assertEqual(self.feed(22,None,status="stale",age=10), "sensor_unavailable")
        self.assertEqual(self.feed(24,0,age=2.001), "sensor_unavailable")
        self.assertEqual(self.feed(26,0,age=-1), "sensor_unavailable")
        for value in (None, -1, 1024, True):
            invalid = reading(28,98).model_copy(update={"light":value})
            self.rules.evaluate(invalid, at(28))
            self.assertIsNone(self.rules.status()["adc"])
        self.assertEqual(self.hold(30,48,0), "dark_pending")
        self.assertEqual(self.db.history(), [])

    def test_replays_older_samples_and_delayed_publications(self):
        self.hold(0,18,100)
        for _ in range(20):
            self.rules.evaluate(reading(18,100), at(20))
        self.rules.evaluate(reading(16,780), at(20))
        self.assertEqual(self.feed(20,100,age=2), "dark_pending")
        self.rules.evaluate(reading(22,100), at(32))
        self.assertEqual(self.rules.status()["state"], "sensor_unavailable")
        self.assertEqual(self.feed(34,100), "dark_pending")
        self.assertEqual(self.rules.status()["pending_since"], at(34).isoformat())
        self.assertEqual(self.db.history(), [])

    def test_gap_resets_activation_and_recovery(self):
        self.hold(0,18,100)
        self.assertEqual(self.hold(22,40,100), "dark_pending")
        self.assertEqual(self.feed(42,100), "too_dark")
        self.hold(44,52,780)
        self.rules.tick(at(56))
        self.assertEqual(self.rules.status()["state"], "sensor_unavailable")
        self.assertEqual(self.hold(58,66,780), "too_dark")
        self.assertEqual(self.feed(68,780), "normal")

    def test_persistence_without_carrying_partial_durations(self):
        self.sensors.insert(reading(0,105))
        before = self.sensors.recent(1)
        self.hold(0,20,105)
        self.hold(22,30,783)
        self.db.initialize()
        self.rules = LightRules(LightConfig(), self.db)
        self.assertEqual(self.hold(100,108,783), "too_dark")
        self.assertEqual(self.feed(110,783), "normal")
        self.assertEqual(self.db.restore(), (None, at(110).isoformat()))
        self.assertEqual(self.sensors.recent(1), before)
        self.assertEqual(len(self.db.history()), 2)

    def test_cairo_hours_dst_and_midnight(self):
        cfg = LightConfig(hours="08:00-18:00")
        self.assertIsNone(cfg.period(at(-1)))
        self.assertIsNotNone(cfg.period(at(0)))
        self.assertIsNone(cfg.period(at(36000)))
        self.assertIsNotNone(cfg.period(datetime(2026,7,1,5,tzinfo=timezone.utc)))
        night = LightConfig(hours="22:00-06:00")
        self.assertEqual(night.period(at(-36000)), night.period(at(-18000)))
        self.assertIsNotNone(night.period(at(-18000)))
        self.assertIsNone(night.period(at(0)))
        self.assertIsNotNone(LightConfig().period(at(-18000)))

    def test_schedule_closes_alert_without_claiming_recovery(self):
        self.rules = LightRules(LightConfig(hours="08:00-08:01"), self.db)
        self.assertEqual(self.feed(-2,89), "monitoring_inactive")
        self.assertEqual(self.hold(0,20,89), "too_dark")
        self.assertEqual(self.feed(60,89), "monitoring_inactive")
        self.assertIsNone(self.rules.status()["last_recovery_at"])
        self.assertEqual(self.db.history()[0]["event_type"], "schedule_ended")
        self.assertEqual(self.feed(86400,89), "dark_pending")

    def test_invalid_configuration_rejected(self):
        for values in (dict(hours="08:00-08:00"), dict(dark_recovery=390),
                       dict(bright_threshold=1024), dict(recovery_duration_seconds=0)):
            with self.assertRaises(ValueError):
                LightConfig(**values)
