"""Independent LDR rules. Only new observations can advance a duration."""

import os
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from phase2.backend.schemas import Reading
from phase2.database.light_database import LightDatabase


DARK_THRESHOLD = 400
DARK_RECOVERY = 470
BRIGHT_THRESHOLD = 920
BRIGHT_RECOVERY = 880
ALERT_DURATION_SECONDS = 20
RECOVERY_DURATION_SECONDS = 10

# The Pi samples once per second and publishes every two seconds. Allow
# scheduling jitter, but never bridge a missing two-second publication.
MAX_GAP = timedelta(seconds=3.5)
MAX_SENSOR_AGE = timedelta(seconds=2)
MAX_AGE = timedelta(seconds=4)


@dataclass(frozen=True)
class LightConfig:
    dark_threshold: int = DARK_THRESHOLD
    dark_recovery: int = DARK_RECOVERY
    bright_threshold: int = BRIGHT_THRESHOLD
    bright_recovery: int = BRIGHT_RECOVERY
    alert_duration_seconds: int = ALERT_DURATION_SECONDS
    recovery_duration_seconds: int = RECOVERY_DURATION_SECONDS
    hours: str = "24h"

    @classmethod
    def from_env(cls):
        options = {}
        for field in fields(cls):
            value = os.getenv("SMARTROOM_LIGHT_" + field.name.upper())
            if value is not None:
                options[field.name] = value.strip() if field.name == "hours" else int(value)
        return cls(**options)

    def __post_init__(self):
        if not (0 <= self.dark_threshold < self.dark_recovery < self.bright_recovery
                < self.bright_threshold <= 1023):
            raise ValueError("Light thresholds and recovery bands must be ordered in 0–1023")
        if min(self.alert_duration_seconds, self.recovery_duration_seconds) <= 0:
            raise ValueError("Light monitoring durations must be positive")
        if self.hours != "24h":
            start, end = self._hours()
            if start == end:
                raise ValueError("Use 24h for all-day light monitoring")
            ZoneInfo("Africa/Cairo")  # Validate timezone support at configuration time.

    def _hours(self):
        start, end = self.hours.split("-")
        return datetime.strptime(start, "%H:%M").time(), datetime.strptime(end, "%H:%M").time()

    def period(self, instant: datetime):
        """Identify the daily Cairo session, including an overnight session."""
        if self.hours == "24h":
            return "24h"
        local = instant.astimezone(ZoneInfo("Africa/Cairo"))
        start, end = self._hours()
        if start <= local.time() < end or (start > end and local.time() >= start):
            return local.date()
        if start > end and local.time() < end:
            return local.date() - timedelta(days=1)
        return None


class LightRules:
    """Owned by one monitor thread. Restore alerts, never partial durations."""

    def __init__(self, config: LightConfig, database: LightDatabase):
        self.config = config
        self.database = database
        self.alert, self.last_recovery = database.restore()
        self.published = self.observed = self.cutoff = None
        self.adc = None
        self.period = None
        self._reset_timers()

    def _reset_timers(self):
        self.pending = self.pending_since = self.recovery_since = None

    def interrupt(self, now):
        self.published = self.cutoff = now
        self.adc = self.observed = None
        self._reset_timers()

    def _resolve(self, kind, when, adc, reason):
        stamp = when.isoformat()
        event = self.database.append(kind, self.alert["alert"], self.alert["detected_at"],
                                     stamp, adc, reason)
        if kind == "recovered":
            self.last_recovery = stamp
        self.alert = self.recovery_since = None
        return event

    def tick(self, now):
        """Invalidate silent sensors and handle schedule changes without inferring recovery."""
        period = self.config.period(now)
        if period != self.period:
            self.period = period
            self._reset_timers()
        if self.observed and (now - self.published > MAX_GAP or now - self.observed > MAX_AGE):
            self.interrupt(self.published)
        if self.alert and (period is None or
                           self.config.period(datetime.fromisoformat(self.alert["detected_at"])) != period):
            return self._resolve("schedule_ended", now, None, "Monitoring period ended")
        return None

    def evaluate(self, reading: Reading, now: datetime):
        """Use UTC sample time, publication time and receipt time for distinct checks."""
        event = self.tick(now)
        published = reading.timestamp
        if self.published and published <= self.published:
            return event
        sensor = reading.sensors.ldr
        sample, adc = sensor.last_valid_at, reading.light
        if (not sensor.available or sensor.status != "ok" or sample is None
                or type(adc) is not int or not 0 <= adc <= 1023
                or not timedelta(0) <= published - sample <= MAX_SENSOR_AGE
                or not timedelta(0) <= now - published <= MAX_GAP or now - sample > MAX_AGE):
            self.interrupt(min(now, published))
            return event
        if (self.cutoff and sample < self.cutoff) or (self.observed and sample <= self.observed):
            return event
        if self.observed and (sample - self.observed > MAX_GAP or published - self.published > MAX_GAP):
            self._reset_timers()
        self.adc, self.observed, self.published = adc, sample, published
        if self.period is None or self.config.period(sample) != self.period:
            self._reset_timers()
            return event

        c = self.config
        extreme = ("too_dark" if adc <= c.dark_threshold else
                   "too_bright" if adc >= c.bright_threshold else None)
        # An abrupt change from one extreme to the other starts both the
        # old alert's recovery and the opposite threshold's timer.
        if self.alert and extreme == self.alert["alert"]:
            extreme = None
        if extreme != self.pending:
            self.pending = extreme
            self.pending_since = sample if extreme else None
        if self.alert:
            dark = self.alert["alert"] == "too_dark"
            recovering = adc >= c.dark_recovery if dark else adc <= c.bright_recovery
            if not recovering:
                self.recovery_since = None
            elif self.recovery_since is None:
                self.recovery_since = sample
            elif (sample - self.recovery_since).total_seconds() >= c.recovery_duration_seconds:
                rule = f"≥ {c.dark_recovery}" if dark else f"≤ {c.bright_recovery}"
                return self._resolve("recovered", sample, adc,
                                     f"Light {rule} ADC for {c.recovery_duration_seconds} s")
        elif self.pending and (sample - self.pending_since).total_seconds() >= c.alert_duration_seconds:
            rule = f"≤ {c.dark_threshold}" if extreme == "too_dark" else f"≥ {c.bright_threshold}"
            stamp = sample.isoformat()
            event = self.database.append("activated", extreme, stamp, stamp, adc,
                                         f"Light {rule} ADC for {c.alert_duration_seconds} s")
            if event:
                self.alert = event
            self._reset_timers()
        return event

    def status(self):
        active = self.period is not None
        available = self.adc is not None
        if not active:
            state = "monitoring_inactive"
        elif not available:
            state = "sensor_unavailable"
        elif self.alert:
            state = self.alert["alert"]
        elif self.pending:
            state = "dark_pending" if self.pending == "too_dark" else "bright_pending"
        else:
            state = "normal"
        alert = self.alert if active and available else None
        return {
            "state": state, "adc": self.adc, "sensor_available": available,
            "monitoring_active": active, "config": asdict(self.config),
            "observed_at": self.observed.isoformat() if self.observed else None,
            "pending_since": self.pending_since.isoformat() if self.pending_since else None,
            "recovery_since": self.recovery_since.isoformat() if self.recovery_since else None,
            "reason": alert["reason"] if alert else None,
            "detected_at": alert["detected_at"] if alert else None,
            "last_recovery_at": self.last_recovery,
        }
