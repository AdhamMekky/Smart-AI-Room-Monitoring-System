"""Explicit offline training. Running this replaces the model, metadata and test report."""

import json
import platform
from importlib.metadata import version

import joblib
import numpy as np
from sklearn.ensemble import IsolationForest

if __package__:
    from .evaluate_model import PROCESSED, ROOMS, evaluate, read_split, write_report
    from .predict import FEATURE_ORDER, METADATA_PATH, MODEL_PATH, load_model, sha256
else:
    from evaluate_model import PROCESSED, ROOMS, evaluate, read_split, write_report
    from predict import FEATURE_ORDER, METADATA_PATH, MODEL_PATH, load_model, sha256


# Chosen on training alert volume only. Contamination changes the threshold,
# so the same training scores can be used for all candidate settings.
CONTAMINATION = 0.01


def compare_thresholds(model, train):
    scores = model.score_samples(train)
    comparison = {}
    for setting in ("auto", 0.005, 0.01, 0.02, 0.05):
        offset = -0.5 if setting == "auto" else float(np.percentile(scores, setting * 100))
        if setting == CONTAMINATION and offset != model.offset_:
            raise ValueError("Selected cutoff differs from the fitted estimator")
        flags = scores < offset
        comparison[str(setting)] = {
            "offset": offset, "flagged": int(flags.sum()),
            "flagged_with_motion": int(train[flags, 2].sum()),
            "fraction": float(flags.mean()),
        }
        print(f"Train {setting}: {flags.sum()} flagged ({flags.mean():.3%})")
    return comparison


def main():
    train, keys = read_split("train")
    training_rooms = {}
    for room in ROOMS:
        dates = [date for source, date in keys if source == room]
        training_rooms[room] = {"rows": len(dates), "first": dates[0], "last": dates[-1]}
    model = IsolationForest(n_estimators=100, random_state=42, contamination=CONTAMINATION,
                            max_samples="auto", n_jobs=1)
    model.fit(train)
    comparison = compare_thresholds(model, train)
    MODEL_PATH.parent.mkdir(exist_ok=True)
    joblib.dump(model, MODEL_PATH, compress=3)
    metadata = {
        "estimator": "sklearn.ensemble.IsolationForest",
        "model_sha256": sha256(MODEL_PATH),
        "feature_order": FEATURE_ORDER,
        "units": ["Celsius", "percent RH", "any PIR activity over five minutes (0/1)"],
        "parameters": model.get_params(),
        "max_samples_resolved": int(model.max_samples_),
        "offset": float(model.offset_),
        "anomaly_score": "Negative decision_function. Positive means anomaly. Zero is normal.",
        "training": {
            "source": "https://zenodo.org/records/11573783",
            "file": "datasets/processed/train.csv",
            "split": "Earliest 80% per room, rounded down. No shuffling or scaling.",
            "rows": len(train), "rooms": training_rooms,
            "sha256": sha256(PROCESSED / "train.csv"),
            "metadata_sha256": sha256(PROCESSED / "train_metadata.csv"),
            "ranges": {k: [float(col.min()), float(col.max())]
                       for k, col in zip(FEATURE_ORDER, train.T)},
            "motion_positive": int(train[:, 2].sum()),
        },
        "training_threshold_comparison": comparison,
        "selection": "Largest tested fixed fraction below three flagged windows per 288 training windows. Provisional alert budget, no anomaly labels.",
        "python": platform.python_version(),
        "platform": platform.platform(),
        "dependencies": {name: version(name) for name in
                         ("scikit-learn", "numpy", "scipy", "joblib", "threadpoolctl")},
    }
    METADATA_PATH.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")

    # First use of test data occurs after the fitted estimator and cutoff are saved.
    test, test_keys = read_split("test")
    if any(date <= training_rooms[room]["last"] for room, date in test_keys):
        raise ValueError("Test must follow training within each room")
    restored = load_model()
    labels, scores = evaluate(restored, test, test_keys)
    np.testing.assert_array_equal(restored.predict(test), model.predict(test))
    np.testing.assert_array_equal(scores, -model.decision_function(test))
    print(f"Exact reload match on all {len(test)} test predictions and scores.")
    write_report(test, test_keys, labels, scores)


if __name__ == "__main__":
    main()
