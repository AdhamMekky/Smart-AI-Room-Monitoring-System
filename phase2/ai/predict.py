"""Inference only. Load once and reuse the detector for complete five-minute windows."""

import argparse
import hashlib
import json
from pathlib import Path

import joblib
import numpy as np
from sklearn.ensemble import IsolationForest

if __package__:
    from .preprocessing import FEATURE_ORDER, prepare_features
else:
    from preprocessing import FEATURE_ORDER, prepare_features


MODEL_PATH = Path(__file__).resolve().parent / "models" / "isolation_forest.joblib"
METADATA_PATH = MODEL_PATH.with_suffix(".json")


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_window(*, temperature, humidity, motion):
    """Require binary activity over five minutes, never a raw PIR event count."""
    values = prepare_features(temperature=temperature, humidity=humidity, motion=motion)
    if float(motion) not in (0, 1):
        raise ValueError("motion must be 0 or 1 for the complete five-minute window")
    if not -273.15 <= values.temperature <= float(np.finfo(np.float32).max):
        raise ValueError("Invalid temperature in Celsius")
    return values


def load_model() -> IsolationForest:
    """Only load the locally generated, trusted pair. A hash detects mix-ups, not trust."""
    metadata = json.loads(METADATA_PATH.read_text(encoding="utf-8"))
    if tuple(metadata["feature_order"]) != FEATURE_ORDER:
        raise ValueError("Model feature order does not match preprocessing")
    if sha256(MODEL_PATH) != metadata["model_sha256"]:
        raise ValueError("Model does not match its metadata")
    model = joblib.load(MODEL_PATH)
    if not isinstance(model, IsolationForest) or model.n_features_in_ != len(FEATURE_ORDER):
        raise ValueError("Expected a three-feature Isolation Forest")
    return model


def predict(model, *, temperature, humidity, motion):
    """Return a label and signed anomaly margin. Positive scores indicate anomalies.

    Call only after collecting a valid five-minute window. Pass 1 for any
    motion and 0 for none. Skip warm-up, missing or incomplete windows.
    """
    row = validate_window(temperature=temperature, humidity=humidity, motion=motion)
    score = -float(model.decision_function([row])[0])
    return {"label": "anomaly" if score > 0 else "normal", "anomaly_score": score}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--temperature", type=float, required=True, help="degrees Celsius")
    parser.add_argument("--humidity", type=float, required=True, help="relative humidity in percent")
    parser.add_argument("--motion", type=int, choices=(0, 1), required=True,
                        help="any PIR activity over a complete five-minute window")
    args = parser.parse_args()
    try:
        print(json.dumps(predict(load_model(), **vars(args))))
    except ValueError as error:
        parser.error(str(error))
