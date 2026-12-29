"""Read one completed UTC window without modifying SQLite or running inference.

Pass a dedicated SQLite reader (preferably mode=ro) to aggregate_window.
Brief PIR activity between two-second MQTT publications can be missed even
with perfect snapshot coverage. A zero means no motion was observed.
"""

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from .preprocessing import INTERVAL, Features, prepare_features


EXPECTED_SNAPSHOTS = INTERVAL // timedelta(seconds=2)
MIN_PIR_SNAPSHOTS = math.ceil(0.90 * EXPECTED_SNAPSHOTS)
MAX_PIR_GAP = timedelta(seconds=10)
MAX_DHT_AGE = timedelta(seconds=10)
MAX_PIR_AGE = timedelta(seconds=2)  # Same staleness limit as the publisher.


@dataclass(frozen=True)
class Quality:
    snapshots: int
    valid_pir_snapshots: int
    max_pir_gap_seconds: float
    dht11_last_valid_at: datetime | None
    dht11_age_seconds: float | None

    @property
    def pir_coverage(self) -> float:
        return min(1.0, self.valid_pir_snapshots / EXPECTED_SNAPSHOTS)


@dataclass(frozen=True)
class WindowResult:
    window_start: datetime
    window_end: datetime
    status: Literal["ready", "skipped"]
    reason: str | None
    features: Features | None
    quality: Quality | None


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("A timezone-aware datetime is required")
    return value.astimezone(timezone.utc)


def latest_completed_window(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Return [start, end) for the last fully elapsed five-minute period."""
    current = _utc(now or datetime.now(timezone.utc))
    end = current.replace(minute=current.minute // 5 * 5, second=0, microsecond=0)
    return end - INTERVAL, end


def _observation(sensor: dict, published: datetime, *values) -> datetime | None:
    """Validate availability independently of the other sensor and the LDR."""
    status = sensor["status"]
    if status not in ("ok", "error", "stale", "warming_up", "initializing"):
        raise ValueError("unknown sensor status")
    available = status == "ok"
    if sensor["available"] is not available:
        raise ValueError("availability conflicts with status")
    if any((v is not None) != available for v in values):
        raise ValueError("availability conflicts with measurement")
    last = sensor["last_valid_at"]
    observed = _utc(datetime.fromisoformat(last)) if last is not None else None
    if observed is not None and observed > published:
        raise ValueError("observation is later than its publication")
    if available and observed is None:
        raise ValueError("missing observation timestamp")
    return observed if available else None


def aggregate_window(
    connection: sqlite3.Connection,
    window_start: datetime,
    window_end: datetime,
    *,
    now: datetime | None = None,
) -> WindowResult:
    """Build ordered model inputs from one aligned interval of committed readings.

    Invalid data returns a skipped result with no feature vector. Invalid caller
    boundaries raise ValueError. SQLite errors propagate so the worker can retry.
    The caller owns the connection and should use a separate reader from the writer.
    """
    start, end = _utc(window_start), _utc(window_end)
    if end - start != INTERVAL or start.minute % 5 or start.second or start.microsecond:
        raise ValueError("Expected one UTC-aligned five-minute window")
    if end > _utc(now or datetime.now(timezone.utc)):
        return WindowResult(start, end, "skipped", "Window is not complete", None, None)

    # Compare the indexed ISO UTC text directly, as stored by Database.insert.
    rows = connection.execute(
        """SELECT timestamp, temperature, humidity, motion, sensors
           FROM readings WHERE timestamp >= ? AND timestamp < ?""",
        (start.isoformat(), end.isoformat()),
    )
    snapshots = 0
    pir_times = set()
    pir_samples = {}
    dht_samples = {}
    warming_up = False
    invalid = None
    for timestamp, temperature, humidity, motion, metadata in rows:
        snapshots += 1
        try:
            published = _utc(datetime.fromisoformat(timestamp))
            sensors = json.loads(metadata)
            pir = sensors["pir"]
            if pir["status"] in ("initializing", "warming_up"):
                warming_up = True
            pir_time = _observation(pir, published, motion)
            if pir_time is not None:
                if motion not in (0, 1):
                    raise ValueError("invalid PIR value")
                # Don't carry a motion indication across the start boundary.
                if pir_time >= start and published - pir_time <= MAX_PIR_AGE:
                    if pir_samples.setdefault(pir_time, motion) != motion:
                        raise ValueError("conflicting PIR values for one observation")
                    pir_times.add(published)

            observed = _observation(sensors["dht11"], published, temperature, humidity)
            if observed is not None:
                if not math.isfinite(temperature) or temperature < -273.15 or not 0 <= humidity <= 100:
                    raise ValueError("invalid DHT11 measurement")
                # Multiple publications can repeat a single DHT11 observation.
                pair = (temperature, humidity)
                if dht_samples.setdefault(observed, pair) != pair:
                    raise ValueError("conflicting DHT11 values for one observation")
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
            invalid = f"Invalid sensor data at {timestamp}: {exc}"

    # Distinct publication times prevent tied snapshots inflating coverage.
    times = [start, *sorted(pir_times), end]
    gap = max(b - a for a, b in zip(times, times[1:]))
    dht_time = max(dht_samples, default=None)
    age = end - dht_time if dht_time is not None else None
    quality = Quality(
        snapshots=snapshots,
        valid_pir_snapshots=len(pir_times),
        max_pir_gap_seconds=gap.total_seconds(),
        dht11_last_valid_at=dht_time,
        dht11_age_seconds=age.total_seconds() if age is not None else None,
    )

    def skip(reason):
        return WindowResult(start, end, "skipped", reason, None, quality)

    if not snapshots:
        return skip("No stored snapshots")
    if warming_up:
        return skip("PIR initializing or warming up during window")
    if invalid:
        return skip(invalid)
    if len(pir_times) < MIN_PIR_SNAPSHOTS:
        return skip(f"Insufficient PIR coverage: {len(pir_times)}/{EXPECTED_SNAPSHOTS} valid snapshots")
    if gap > MAX_PIR_GAP:
        return skip(f"PIR gap of {gap.total_seconds():g} seconds exceeds 10 seconds")
    if dht_time is None or age is None:
        return skip("No valid DHT11 temperature and humidity pair")
    if age > MAX_DHT_AGE:
        return skip("DHT11 observation older than 10 seconds at window end")

    temperature, humidity = dht_samples[dht_time]
    features = prepare_features(
        temperature=temperature, humidity=humidity, motion=any(pir_samples.values())
    )
    return WindowResult(start, end, "ready", None, features, quality)
