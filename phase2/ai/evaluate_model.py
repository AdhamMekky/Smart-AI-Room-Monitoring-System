"""Evaluate the saved detector against the real holdout without fitting or writing."""

import csv
import json
from datetime import datetime
from pathlib import Path

import numpy as np

if __package__:
    from .predict import FEATURE_ORDER, METADATA_PATH, load_model, predict, validate_window
else:
    from predict import FEATURE_ORDER, METADATA_PATH, load_model, predict, validate_window


ROOT = Path(__file__).resolve().parent
PROCESSED = ROOT / "datasets" / "processed"
REPORT = ROOT / "reports" / "test_predictions.csv"
ROOMS = ("Room_A", "Room_B")


def read_split(name):
    """Keep metadata separate from the numeric feature matrix."""
    rows, keys = [], []
    last = {}
    with (PROCESSED / f"{name}.csv").open(newline="", encoding="utf-8") as data, \
            (PROCESSED / f"{name}_metadata.csv").open(newline="", encoding="utf-8") as meta:
        features, metadata = csv.DictReader(data), csv.DictReader(meta)
        if features.fieldnames != list(FEATURE_ORDER) or metadata.fieldnames != ["timestamp", "room"]:
            raise ValueError(f"Unexpected {name} headers or feature order")
        for row, info in zip(features, metadata, strict=True):
            room = info["room"]
            time = datetime.fromisoformat(info["timestamp"])
            if room not in ROOMS or time.tzinfo is None or (room in last and time <= last[room]):
                raise ValueError(f"Invalid {name} metadata at {info}")
            last[room] = time
            keys.append((room, info["timestamp"]))
            rows.append(validate_window(**row))
    if set(last) != set(ROOMS):
        raise ValueError(f"Missing room in {name}")
    return np.asarray(rows), keys


def evaluate(model, x, keys):
    scores = -model.decision_function(x)
    labels = np.where(model.predict(x) == -1, "anomaly", "normal")
    np.testing.assert_array_equal(scores > 0, labels == "anomaly")
    rooms = np.array([room for room, _ in keys])
    for group in ("All", *ROOMS):
        mask = rooms == group if group != "All" else np.ones(len(x), dtype=bool)
        flagged = mask & (labels == "anomaly")
        print(f"{group}: {mask.sum() - flagged.sum()} normal, {flagged.sum()} anomaly "
              f"({flagged.sum() / mask.sum():.3%}), {int(x[flagged, 2].sum())} with motion")
        if group == "All":
            continue
        # Check the single-window inference interface on real examples of each label.
        for label in ("normal", "anomaly"):
            ids = np.flatnonzero(mask & (labels == label))
            if not len(ids):
                continue
            i = ids[np.argmax(scores[ids])] if label == "anomaly" else ids[0]
            result = predict(model, **dict(zip(FEATURE_ORDER, x[i])))
            if result["label"] != label or not np.isclose(result["anomaly_score"], scores[i], atol=1e-12, rtol=0):
                raise ValueError("Single-window prediction differs from batch evaluation")
            print(f"  {keys[i][1]} {x[i]} {label} {scores[i]:+.8f}")
    return labels, scores


def write_report(x, keys, labels, scores):
    REPORT.parent.mkdir(exist_ok=True)
    with REPORT.open("w", newline="", encoding="utf-8") as out:
        writer = csv.writer(out)
        writer.writerow(("room", "timestamp", *FEATURE_ORDER, "label", "anomaly_score"))
        for key, row, label, score in zip(keys, x, labels, scores, strict=True):
            writer.writerow((*key, row[0], row[1], int(row[2]), label, float(score)))


def main():
    x, keys = read_split("test")
    model = load_model()
    labels, scores = evaluate(model, x, keys)
    metadata = json.loads(METADATA_PATH.read_text(encoding="utf-8"))
    raw = model.score_samples(x)
    print("Comparison only, using cutoffs saved from training:")
    for setting, info in metadata["training_threshold_comparison"].items():
        flags = raw < info["offset"]
        print(f"  {setting}: {flags.sum()} test flags, {int(x[flags, 2].sum())} with motion")
    with REPORT.open(newline="", encoding="utf-8") as source:
        for i, (row, key) in enumerate(zip(csv.DictReader(source), keys, strict=True)):
            if (row["room"], row["timestamp"]) != key or row["label"] != labels[i]:
                raise ValueError(f"Different record or prediction at test index {i}")
            if [float(row[k]) for k in FEATURE_ORDER] != x[i].tolist():
                raise ValueError(f"Different features at test index {i}")
            if not abs(float(row["anomaly_score"]) - scores[i]) <= 1e-12:
                raise ValueError(f"Different score at test index {i}")
    print(f"Verified {len(keys)} labels and scores against {REPORT.name} (tolerance 1e-12).")


if __name__ == "__main__":
    main()
