"""
Model evaluation on LABELLED SYNTHETIC data (Week 2).

Run it yourself (no database needed):
    python -m backend.tunisovereign_core.ml.evaluation --days 14 --seed 42

HOW THE EVALUATION WORKS
------------------------
1. The simulator generates ``days`` of hourly data for every medication position. We tell it to hide a few
   anomaly windows, so we KNOW which hours are unusual (the "answer key"). The answers are only used to
   grade the model, never to train it.
2. Chronological split: the first 70 % of the time is TRAINING data, the last 30 % is TEST data. We never
   shuffle, because a real system only knows the past when it predicts the future (shuffling would leak
   future information into training = "data leakage").
3. Normal levels (the baseline of each position) are learned from the training part ONLY. The features of a
   test hour use only values up to that hour.
4. The model parameters (contamination, trees, seed) are fixed in advance. They are NOT tuned on the test data.
5. We report precision, recall, F1 and the confusion matrix for the "unusual hour" class. We do NOT report
   accuracy, because only about 1-2 % of hours are anomalies: a model that always says "normal" would score
   98 % accuracy and be useless (this is the class imbalance problem).

LIMITATIONS (please read before quoting any number):
* The data is synthetic and the anomalies are simple and clearly visible, so real-world performance
  would be lower.
* The evaluation is partly circular: we grade the detector on anomalies that we invented with our own
  simulator. The injected stock loss and the rule threshold were chosen by the same team, and the
  stock-balance rule was added AFTER a first run found 0 of 56 stock-loss hours.
* These numbers show that the pipeline works end to end. They are NOT proof of performance on real CNAM,
  PCT or hospital data, and must never be presented as such.
"""
import argparse
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from sklearn.metrics import confusion_matrix, f1_score, precision_score, recall_score

from simulator.tunisian_simulator import generate_telemetry_batch

from .anomaly_detection import DetectorSettings, MedicationAnomalyDetector
from .forecasting import ForecastSettings, forecast_shortage
from .records import HourlyRecord, InsufficientDataError, InvalidInputError, make_hourly_records

# Anomaly kinds from the simulator that are "point anomalies" an hourly detector can be graded on.
GRADED_KINDS = ("ABNORMAL_CONSUMPTION", "UNEXPECTED_DEPLETION")
EVALUATION_START = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)  # fixed so results are reproducible


def make_evaluation_plan(node_codes: List[str], total_hours: int, train_fraction: float) -> Dict[str, tuple]:
    """
    Decide which positions get a hidden anomaly window, and when. Deterministic (no randomness).

    * every 5th position starts with an ABNORMAL_CONSUMPTION window in the TEST period,
    * every 5th position (offset 2) gets an UNEXPECTED_DEPLETION window in the TEST period,
    * some other positions get a window in the TRAINING period, so the training data is a little "dirty"
      like real data. IsolationForest is unsupervised, so it does not use these answers.
    Each window lasts 4 hours.
    """
    train_end = int(total_hours * train_fraction)
    plan: Dict[str, tuple] = {}
    for index, node_code in enumerate(sorted(node_codes)):
        if index % 5 == 0:
            start = train_end + 15 + (index % 7) * 10
            plan[node_code] = ("ABNORMAL_CONSUMPTION", start, start + 4)
        elif index % 5 == 2:
            start = train_end + 10 + (index % 6) * 11
            plan[node_code] = ("UNEXPECTED_DEPLETION", start, start + 4)
        elif index % 9 == 1:
            start = 60 + (index % 10) * 12
            plan[node_code] = ("ABNORMAL_CONSUMPTION", start, start + 4)
    return plan


def build_evaluation_dataset(days: int = 14, seed: int = 42, train_fraction: float = 0.7) -> List[HourlyRecord]:
    """Generate synthetic hourly records with hidden labels (``label_kind``)."""
    if not isinstance(days, int) or days < 7 or days > 60:
        raise InvalidInputError("days must be a whole number between 7 and 60.")
    if not 0.5 <= train_fraction <= 0.9:
        raise InvalidInputError("train_fraction must be between 0.5 and 0.9.")

    from backend.tunisovereign_core import seed_data

    total_hours = days * 24
    node_codes = [n["node_code"] for n in seed_data.build_nodes()]
    plan = make_evaluation_plan(node_codes, total_hours, train_fraction)
    packets = generate_telemetry_batch(
        hours=total_hours, seed=seed, start=EVALUATION_START, anomaly_plan=plan
    )

    # The simulator stamps every packet with the true label; we copy it onto the records.
    readings, labels = [], {}
    for packet in packets:
        timestamp = datetime.fromisoformat(packet["iso_timestamp"])
        readings.append((packet["node_code"], timestamp, packet["metric_type"], packet["value"]))
        if packet["metric_type"] == "DISPENSED_UNITS" and packet["anomaly_kind"] in GRADED_KINDS:
            labels[(packet["node_code"], timestamp)] = packet["anomaly_kind"]

    records, _ = make_hourly_records(readings)
    for record in records:
        record.label_kind = labels.get((record.node_code, record.timestamp), "")
    return records


def split_by_time(records: List[HourlyRecord], train_fraction: float = 0.7) -> Tuple[List[HourlyRecord], datetime]:
    """Training records = everything before the cut time. Returns (training_records, cut_time)."""
    if not records:
        raise InsufficientDataError("No records to split.")
    first = min(r.timestamp for r in records)
    last = max(r.timestamp for r in records)
    cut_time = first + (last - first) * train_fraction
    return [r for r in records if r.timestamp < cut_time], cut_time


def evaluate_detector(
    days: int = 14,
    seed: int = 42,
    settings: Optional[DetectorSettings] = None,
    train_fraction: float = 0.7,
    records: Optional[List[HourlyRecord]] = None,
) -> dict:
    """Train on the past, test on the future, and report real metrics. ``records`` lets callers reuse a dataset."""
    settings = settings or DetectorSettings()
    settings.validate()  # fail fast, before the (slower) data generation
    if records is None:
        records = build_evaluation_dataset(days, seed, train_fraction)
    train_records, cut_time = split_by_time(records, train_fraction)

    detector = MedicationAnomalyDetector(settings).fit(train_records)
    # Score ALL records so that early test hours can use the training hours as history, then keep the test part.
    results = detector.score(records)
    test_pairs = [(rec, res) for rec, res in zip(_same_order(records, results), results) if rec.timestamp >= cut_time]

    y_true = [1 if rec.label_is_anomaly else 0 for rec, _ in test_pairs]
    y_pred = [1 if res.is_unusual else 0 for _, res in test_pairs]
    if sum(y_true) == 0:
        raise InsufficientDataError("The test period contains no labelled anomalies, so metrics are undefined.")

    matrix = confusion_matrix(y_true, y_pred, labels=[0, 1])
    tn, fp, fn, tp = (int(x) for x in matrix.ravel())

    # Recall for each kind of anomaly separately.
    found_by_kind, total_by_kind = Counter(), Counter()
    for rec, res in test_pairs:
        if rec.label_is_anomaly:
            total_by_kind[rec.label_kind] += 1
            if res.is_unusual:
                found_by_kind[rec.label_kind] += 1

    return {
        "data": "SYNTHETIC (simulator with hidden labelled anomalies) - not real CNAM data",
        "method": "IsolationForest, chronological train/test split, baselines learned from training only",
        "parameters": {
            "days": days, "seed": seed, "train_fraction": train_fraction, "n_estimators": settings.n_estimators,
            "contamination": settings.contamination, "random_state": settings.random_state,
        },
        "rows": {
            "training": len(train_records),
            "test": len(test_pairs),
            "test_anomalies": sum(y_true),
            "test_anomaly_share": round(sum(y_true) / len(y_true), 4),
        },
        "precision": round(float(precision_score(y_true, y_pred, zero_division=0)), 4),
        "recall": round(float(recall_score(y_true, y_pred, zero_division=0)), 4),
        "f1_score": round(float(f1_score(y_true, y_pred, zero_division=0)), 4),
        "confusion_matrix": {
            "layout": "rows = truth (normal, anomaly), columns = prediction (normal, anomaly)",
            "matrix": [[tn, fp], [fn, tp]],
            "true_negative": tn, "false_positive": fp, "false_negative": fn, "true_positive": tp,
        },
        "recall_by_kind": {kind: f"{found_by_kind[kind]}/{total}" for kind, total in total_by_kind.items()},
        "notes": [
            "Accuracy is not reported on purpose: anomalies are rare, so accuracy would look great even for a useless model.",
            "NOT PROOF OF REAL-WORLD PERFORMANCE: these numbers only show how well the pipeline finds anomalies that WE "
            "injected with our own simulator. They say nothing about real CNAM, PCT or hospital data.",
            "The results are optimistic by construction: the injected anomalies are large and clear, the size of the "
            "injected stock loss (6x normal) and the rule threshold (3x) were chosen by the same team, and the "
            "stock-balance rule was added after a first run missed those events (0 of 56).",
            "The contamination default (0.02) was fixed before looking at test results; the sensitivity table is analysis only.",
        ],
    }


def contamination_sensitivity(days: int = 14, seed: int = 42, values=(0.005, 0.01, 0.02, 0.05)) -> list:
    """
    How do precision and recall change when we change the ``contamination`` setting?

    This is ANALYSIS ONLY. The default (0.02) was fixed before looking at test results; choosing a value
    because it scores best on the test period would be data leakage. The table shows the trade-off:
    expecting more anomalies finds more of them (recall up) but raises more false alarms (precision down).
    """
    records = build_evaluation_dataset(days, seed)
    table = []
    for value in values:
        report = evaluate_detector(days, seed, DetectorSettings(contamination=value), records=records)
        table.append({
            "contamination": value, "precision": report["precision"], "recall": report["recall"],
            "f1_score": report["f1_score"], "false_positives": report["confusion_matrix"]["false_positive"],
        })
    return table


def _same_order(records: List[HourlyRecord], results) -> List[HourlyRecord]:
    """detector.score() returns results grouped by node; rebuild the matching records in that order."""
    by_key = {(r.node_code, r.timestamp): r for r in records}
    return [by_key[(res.node_code, res.timestamp)] for res in results]


# ---------------------------------------------------------------------------------------------------------
# Forecast backtest: pretend we are N days before the end, forecast, then compare with what really happened.
# ---------------------------------------------------------------------------------------------------------
def backtest_forecast(days: int = 14, seed: int = 42, horizon_days: int = 2, window_hours: Optional[int] = None) -> dict:
    """
    Compare forecast demand with the demand that the simulator produced afterwards (synthetic data only).
    ``window_hours`` = None uses the forecast default (168 h, trend allowed); 72 shows the flat-demand variant.
    """
    if not isinstance(days, int) or days < 7 or not isinstance(horizon_days, int) or not 1 <= horizon_days < days - 3:
        raise InvalidInputError("Need days >= 7 and 1 <= horizon_days < days - 3.")

    packets = generate_telemetry_batch(hours=days * 24, seed=seed, start=EVALUATION_START, inject_anomalies=False)
    cut_time = EVALUATION_START + timedelta(days=days - horizon_days)

    history: Dict[str, list] = {}
    actual: Dict[str, float] = {}
    stock_at_cut: Dict[str, Tuple[datetime, float]] = {}
    for packet in packets:
        timestamp = datetime.fromisoformat(packet["iso_timestamp"])
        node = packet["node_code"]
        if packet["metric_type"] == "DISPENSED_UNITS":
            if timestamp < cut_time:
                history.setdefault(node, []).append((timestamp, packet["value"]))
            else:
                actual[node] = actual.get(node, 0.0) + packet["value"]
        elif packet["metric_type"] == "STOCK_LEVEL" and timestamp < cut_time:
            stock_at_cut[node] = (timestamp, packet["value"])  # packets are sorted, so the last one wins

    settings = ForecastSettings(horizon_days=horizon_days)
    if window_hours is not None:
        settings = ForecastSettings(horizon_days=horizon_days, window_hours=window_hours)
    errors = []
    for node, past in history.items():
        stock_time, stock = stock_at_cut[node]
        forecast = forecast_shortage(past, stock, stock_time, settings)
        predicted = forecast.forecast["estimated_demand_over_horizon"]
        if actual.get(node, 0) > 0:
            errors.append(abs(predicted - actual[node]) / actual[node])

    errors.sort()
    return {
        "data": "SYNTHETIC - the 'future' is also simulated",
        "positions_compared": len(errors),
        "horizon_days": horizon_days,
        "window_hours": settings.window_hours,
        "trend_allowed": settings.window_hours >= 24 * settings.min_days_for_trend,
        "median_absolute_percentage_error": round(errors[len(errors) // 2], 4),
        "mean_absolute_percentage_error": round(sum(errors) / len(errors), 4),
        "note": "Percentage error of total demand over the horizon. Weekday patterns (quiet Sundays) are not modelled.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Evaluate the Week 2 models on labelled synthetic data.")
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    print(json.dumps({
        "anomaly_detection": evaluate_detector(args.days, args.seed),
        "contamination_sensitivity_analysis_only": contamination_sensitivity(args.days, args.seed),
        "forecast_backtest_default_168h_window": backtest_forecast(args.days, args.seed),
        "forecast_backtest_flat_72h_window": backtest_forecast(args.days, args.seed, window_hours=72),
    }, indent=2))
