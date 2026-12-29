"""Prepare Zenodo room data with a chronological 80/20 split per room.

Run with Python 3.9+ from any directory. Each train/test CSV contains only
model features. Row N of its corresponding *_metadata.csv describes row N
of that split. Keep the pairs together when filtering or evaluating.

For live inference, use prepare_features with a complete five-minute PIR
window. Pass 1 if any sample detected motion and 0 otherwise. Skip windows
with inadequate coverage, including PIR warm-up. An instantaneous PIR state
does not represent the activity captured by a dataset motion counter.
"""

import csv
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple


DATASETS = Path(__file__).resolve().parent / "datasets"
INTERVAL = timedelta(minutes=5)


class Features(NamedTuple):
    temperature: float
    humidity: float
    motion: int


FEATURE_ORDER = Features._fields


class Record(NamedTuple):
    timestamp: datetime
    room: str
    features: Features


def _number(name, value):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid {name}: {value!r}") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def prepare_features(*, temperature, humidity, motion) -> Features:
    """Return ordered °C, % RH and binary activity from a PIR count or flag.

    The conversion is fixed and learns nothing from either data split.
    Keep unusual temperatures and humidity values outside the observed
    training range so that they remain visible during anomaly detection.
    """
    temp = _number("temperature", temperature)
    rh = _number("humidity", humidity)
    # A live window aggregated with any() supplies a boolean flag.
    count = int(motion) if isinstance(motion, bool) else _number("motion", motion)
    if not 0 <= rh <= 100:
        raise ValueError("Relative humidity must be between 0 and 100 percent")
    if count < 0 or count != int(count):
        raise ValueError("PIR motion must be a non-negative integer count")
    return Features(temp, rh, int(count > 0))


def read_room(path: Path, room: str) -> list[Record]:
    """Validate one intermediate file and sort it by UTC timestamp."""
    records = []
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        headers = reader.fieldnames or []
        for column in ("Date", *FEATURE_ORDER):
            if headers.count(column) != 1:
                raise ValueError(f"{path}: expected exactly one {column!r} column")
        for row in reader:
            try:
                timestamp = datetime.fromisoformat(row["Date"])
                if timestamp.tzinfo is None:
                    raise ValueError("Date requires a timezone")
                timestamp = timestamp.astimezone(timezone.utc)
                if timestamp in seen:
                    raise ValueError(f"Duplicate timestamp {timestamp}")
                features = prepare_features(**{k: row[k] for k in FEATURE_ORDER})
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{path} line {reader.line_num}: {exc}") from exc
            seen.add(timestamp)
            records.append(Record(timestamp, room, features))
    if len(records) < 2:
        raise ValueError(f"{path}: need at least two records to split")
    return sorted(records, key=lambda record: record.timestamp)


def write_split(directory: Path, name: str, records: list[Record]) -> None:
    """Write each feature row and its metadata together in the same order."""
    data_path = directory / f"{name}.csv"
    meta_path = directory / f"{name}_metadata.csv"
    with data_path.open("w", newline="", encoding="utf-8") as data, \
            meta_path.open("w", newline="", encoding="utf-8") as meta:
        features = csv.writer(data)
        metadata = csv.writer(meta)
        features.writerow(FEATURE_ORDER)
        metadata.writerow(("timestamp", "room"))
        for record in records:
            features.writerow(record.features)
            metadata.writerow((record.timestamp.isoformat(sep=" "), record.room))


def main() -> None:
    train, test = [], []
    for room in ("Room_A", "Room_B"):
        path = DATASETS / "data" / "intermi" / room / "df_features.csv"
        records = read_room(path, room)
        cutoff = len(records) * 4 // 5
        train.extend(records[:cutoff])
        test.extend(records[cutoff:])
        gaps = sum(b.timestamp - a.timestamp > INTERVAL
                   for a, b in zip(records, records[1:]))
        print(f"{room}: {cutoff} train, {len(records) - cutoff} test, "
              f"test starts {records[cutoff].timestamp}, {gaps} time gaps")

    output = DATASETS / "processed"
    output.mkdir(exist_ok=True)
    for name, rows in (("train", train), ("test", test)):
        write_split(output, name, rows)
        print(f"{name}: {len(rows)} records")
        for column in ("temperature", "humidity"):
            values = [getattr(r.features, column) for r in rows]
            print(f"  {column}: {min(values)} to {max(values)}")
        active = sum(r.features.motion for r in rows)
        print(f"  motion: 0={len(rows) - active}, 1={active} ({active / len(rows):.2%} active)")


if __name__ == "__main__":
    main()
