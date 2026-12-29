# Step 6 room anomaly detector

The saved model uses three features in order, `temperature` (°C), `humidity` (% RH)
and `motion` (0 or 1 for a complete five-minute interval). Keep room ID and UTC
time for evaluation only. Light and occupancy labels never enter the forest.

## Install and check on the Raspberry Pi

Run from the project root on **64-bit Raspberry Pi OS with CPython 3.13**.
Use a separate virtual environment so the Phase 1 environment stays intact.
If the venv module is missing, install `python3.13-venv` from the OS repository.

```sh
python3.13 -m venv .venv-ai
source .venv-ai/bin/activate
python -m pip install --only-binary=:all: -r phase2/ai/requirements.txt
python phase2/ai/evaluate_model.py
python phase2/ai/predict.py --temperature 23.3 --humidity 19 --motion 1
```

The last command replays a real Room A test window. Expect `normal` and about
−0.014659. The evaluator compares all test labels and scores to
`reports/test_predictions.csv` with a score tolerance of 1e-12. It requires the
processed test CSV and matching metadata. Neither command trains or writes files.

Training and verification ran on Windows with Python 3.14.0. The pinned versions
are scikit-learn 1.8.0, NumPy 2.3.5, SciPy 1.16.3, joblib 1.5.3 and
threadpoolctl 3.6.0. A pip dry run resolved ARM64 Linux wheels for CPython 3.13.
Loading on the physical Pi remains unverified. Check the evaluator before deployment.
If loading or parity fails, check versions and architecture before using predictions.
See [scikit-learn model persistence](https://scikit-learn.org/1.8/model_persistence.html).

## Later FastAPI integration

Import `load_model` and `predict` from `phase2.ai.predict`. Load the trusted local
model once per worker during startup and retain the returned object. Call
`predict(model, temperature=t, humidity=rh, motion=active)` once per complete
five-minute interval. Use valid, recent DHT11 values near the end of the window.
Set `active` to 1 if any valid PIR sample indicated movement and 0 otherwise.
Skip incomplete windows, including PIR warm-up or sensor outages. A binary flag
alone cannot prove window coverage, so the caller must enforce it.

Inputs must be finite. Humidity must be within 0–100 and motion must be binary.
Invalid values raise `ValueError`. The result contains `label` and `anomaly_score`.
The score is the negative of scikit-learn's decision function. A positive margin
means `anomaly`, otherwise the label is `normal`. This is a signed distance from
the decision threshold in score units, with no probability interpretation.

Runtime files are `predict.py`, `preprocessing.py` and the matching
`models/isolation_forest.joblib` and `models/isolation_forest.json` pair.
Only use this project's own trusted artifacts. Joblib can execute code when loading.
The saved hash detects accidental file mismatches and cannot establish provenance.

## Experiment and selection

For an intentional offline rebuild only, run `python phase2/ai/train_model.py`.
This replaces both model files and the test prediction report. The training
script reads 24,244 rows from `datasets/processed/train.csv` and fits 100 trees
with 256 samples per tree, one job and random seed 42. The source is
[Zenodo 11573783](https://zenodo.org/records/11573783), split chronologically
within each room. No scaling or imputation is fitted. The JSON includes full
parameters, dependency versions, training hashes and time ranges.

The [Isolation Forest offset](https://scikit-learn.org/1.8/modules/generated/sklearn.ensemble.IsolationForest.html)
sets the cutoff for the same forest scores. The automatic offset is −0.5.
For fixed fractions, use the corresponding lower percentile of training scores.
Ties at the cutoff remain normal. The chosen 1% setting was fixed before testing.
It was the largest fixed candidate below a provisional budget of three flags per
288 training windows, averaging 2.85. This budget is a project choice, not a
measured anomaly prevalence or a forecast of daily alerts.

| Contamination | Training flags | Test flags | Room A test | Room B test |
|---|---:|---:|---:|---:|
| auto | 7,403 | 1,871 | 1,685 | 186 |
| 0.5% | 114 | 0 | 0 | 0 |
| **1% saved** | **240** | **0** | **0** | **0** |
| 2% | 484 | 2 | 2 | 0 |
| 5% | 1,210 | 128 | 103 | 25 |

The saved model classified all 4,771 Room A and 1,291 Room B test records as
normal (0% flagged). Every label and score matched exactly after reloading.
The alternatives above only illustrate threshold sensitivity.

| Real record (UTC) | °C | RH % | PIR | Saved label | Score |
|---|---:|---:|---:|---|---:|
| A test 2023-11-29 21:15 | 22.6 | 20 | 0 | normal | −0.174722 |
| B test 2023-12-20 06:50 | 21.4 | 21 | 1 | normal | −0.024058 |
| A test 2023-11-30 08:15 | 23.3 | 19 | 1 | normal | −0.014659 |
| A training 2023-10-19 08:20 | 19.8 | 36 | 1 | anomaly | +0.040502 |

No test example crossed the saved cutoff. At 2%, Room A on November 30 at
08:15 and 08:40 UTC would both be anomalies at +0.002768. Both have identical
features. The training example above only demonstrates the positive output.

The holdout spans 21.4–23.5 °C and 15–31% RH, narrower than training
(19.3–27.7 °C and 15–64% RH). Zero flags could reflect limited coverage or
a conservative threshold. There are no anomaly ground-truth labels. All 128
test flags at 5% contain motion, as do 204 of the 240 training flags at 1%.
Routine activity and differences between these offices and the deployed room
could trigger false alerts. Validate with observed local windows before relying
on alerts. Model scores alone do not establish whether a condition is dangerous.
