"""Tests for the evaluation workflow. They run the real evaluation on synthetic data (a few seconds)."""
import math

import pytest

from backend.tunisovereign_core.ml.anomaly_detection import DetectorSettings
from backend.tunisovereign_core.ml.evaluation import (
    backtest_forecast,
    build_evaluation_dataset,
    contamination_sensitivity,
    evaluate_detector,
    make_evaluation_plan,
    split_by_time,
)
from backend.tunisovereign_core.ml.records import InsufficientDataError, InvalidInputError

NODE_CODES = [f"NODE-{i:03d}" for i in range(40)]


@pytest.fixture(scope="module")
def report():
    """One real evaluation run, shared by several tests so the suite stays fast."""
    return evaluate_detector(days=14, seed=42)


# ----------------------------------------------------------------------------- the answer key (hidden anomalies)
def test_anomaly_plan_is_deterministic_and_placed_correctly():
    plan = make_evaluation_plan(NODE_CODES, total_hours=336, train_fraction=0.7)
    assert plan == make_evaluation_plan(NODE_CODES, 336, 0.7)
    train_end = int(336 * 0.7)
    in_test = [w for w in plan.values() if w[1] >= train_end]
    in_train = [w for w in plan.values() if w[2] <= train_end]
    assert len(in_test) > 10 and len(in_train) > 2          # both periods contain anomalies
    assert len(in_test) + len(in_train) == len(plan)        # no window straddles the cut
    assert all(w[2] <= 336 for w in plan.values())          # every window fits inside the data
    assert {w[0] for w in plan.values()} == {"ABNORMAL_CONSUMPTION", "UNEXPECTED_DEPLETION"}


def test_dataset_has_labels_for_both_kinds():
    records = build_evaluation_dataset(days=7, seed=1)
    kinds = {r.label_kind for r in records if r.label_is_anomaly}
    assert kinds == {"ABNORMAL_CONSUMPTION", "UNEXPECTED_DEPLETION"}
    share = sum(r.label_is_anomaly for r in records) / len(records)
    assert 0 < share < 0.05  # rare events: this is a class-imbalance problem


# ----------------------------------------------------------------------------- no data leakage
def test_split_is_chronological_so_the_future_never_trains_the_model():
    records = build_evaluation_dataset(days=7, seed=1)
    train, cut_time = split_by_time(records, train_fraction=0.7)
    test = [r for r in records if r.timestamp >= cut_time]
    assert train and test
    assert max(r.timestamp for r in train) < min(r.timestamp for r in test)
    assert len(train) + len(test) == len(records)  # nothing lost, nothing used twice


def test_cannot_split_nothing():
    with pytest.raises(InsufficientDataError):
        split_by_time([])


# ----------------------------------------------------------------------------- the report
def test_report_contains_all_required_metrics(report):
    for key in ("precision", "recall", "f1_score", "confusion_matrix", "recall_by_kind", "rows", "parameters", "method"):
        assert key in report
    assert "SYNTHETIC" in report["data"]
    assert "accuracy" not in report  # deliberately not reported (class imbalance)


def test_report_discloses_that_it_is_not_proof_of_real_world_performance(report):
    notes = " ".join(report["notes"])
    assert "NOT PROOF OF REAL-WORLD PERFORMANCE" in notes
    assert "real CNAM" in notes and "own simulator" in notes
    assert "optimistic" in notes                       # the results are optimistic by construction
    assert "0 of 56" in notes                           # the rule was added after a first run missed these events
    assert "SYNTHETIC" in report["data"]


def test_confusion_matrix_matches_the_data(report):
    cm = report["confusion_matrix"]
    tn, fp, fn, tp = cm["true_negative"], cm["false_positive"], cm["false_negative"], cm["true_positive"]
    assert cm["matrix"] == [[tn, fp], [fn, tp]]
    assert tn + fp + fn + tp == report["rows"]["test"]            # every test hour is counted once
    assert tp + fn == report["rows"]["test_anomalies"]            # the real anomalies add up


def test_metrics_follow_from_the_confusion_matrix(report):
    cm = report["confusion_matrix"]
    tp, fp, fn = cm["true_positive"], cm["false_positive"], cm["false_negative"]
    expected_precision = tp / (tp + fp) if tp + fp else 0.0
    expected_recall = tp / (tp + fn)
    assert report["precision"] == pytest.approx(expected_precision, abs=1e-4)
    assert report["recall"] == pytest.approx(expected_recall, abs=1e-4)
    f1 = 2 * expected_precision * expected_recall / (expected_precision + expected_recall) if tp else 0.0
    assert report["f1_score"] == pytest.approx(f1, abs=1e-4)
    assert all(math.isfinite(report[k]) and 0 <= report[k] <= 1 for k in ("precision", "recall", "f1_score"))


def test_the_model_finds_clearly_visible_anomalies_better_than_nothing(report):
    # A very loose sanity floor: a model that always answers "normal" has recall 0 and F1 0.
    assert report["recall"] > 0.5
    assert report["f1_score"] > 0.3
    assert report["rows"]["test_anomaly_share"] < 0.05  # rare-event setting really is imbalanced


def test_every_kind_of_anomaly_is_found_at_least_sometimes(report):
    """Regression test: our first evaluation found 0 of 56 unexpected-depletion hours (see anomaly_detection.py)."""
    assert set(report["recall_by_kind"]) == {"ABNORMAL_CONSUMPTION", "UNEXPECTED_DEPLETION"}
    for kind, found_over_total in report["recall_by_kind"].items():
        found, total = (int(x) for x in found_over_total.split("/"))
        assert total > 0 and found > 0, f"{kind}: nothing found ({found_over_total})"


def test_contamination_sensitivity_shows_the_precision_recall_trade_off():
    table = contamination_sensitivity(days=14, seed=42, values=(0.005, 0.05))
    low, high = table
    assert low["false_positives"] < high["false_positives"]  # expecting more anomalies = more false alarms
    assert low["precision"] > high["precision"]
    assert all(0 <= row[k] <= 1 for row in table for k in ("precision", "recall", "f1_score"))


def test_evaluation_is_reproducible(report):
    again = evaluate_detector(days=14, seed=42)
    assert again == report


def test_evaluation_rejects_bad_input():
    with pytest.raises(InvalidInputError):
        evaluate_detector(days=3)
    with pytest.raises(InvalidInputError):
        evaluate_detector(days=14, train_fraction=0.2)
    with pytest.raises(InvalidInputError):
        evaluate_detector(days=14, settings=DetectorSettings(contamination=0))


# ----------------------------------------------------------------------------- forecast backtest
def test_forecast_backtest_reports_honest_errors():
    result = backtest_forecast(days=14, seed=42, horizon_days=2)
    assert "SYNTHETIC" in result["data"]
    assert result["positions_compared"] > 40
    for key in ("median_absolute_percentage_error", "mean_absolute_percentage_error"):
        assert math.isfinite(result[key]) and result[key] >= 0


def test_backtest_reports_both_window_variants_without_hiding_either():
    default = backtest_forecast(days=14, seed=42, horizon_days=2)                    # 168 h: a trend is allowed
    flat = backtest_forecast(days=14, seed=42, horizon_days=2, window_hours=72)      # 72 h: flat demand only
    assert default["window_hours"] == 168 and default["trend_allowed"] is True
    assert flat["window_hours"] == 72 and flat["trend_allowed"] is False
    for result in (default, flat):
        assert result["positions_compared"] > 40
        assert math.isfinite(result["median_absolute_percentage_error"]) and result["median_absolute_percentage_error"] >= 0
        assert math.isfinite(result["mean_absolute_percentage_error"])
    # We only check that both numbers are reported: which variant is better is an empirical result, not a promise.


def test_backtest_rejects_a_horizon_that_leaves_no_history():
    with pytest.raises(InvalidInputError):
        backtest_forecast(days=7, horizon_days=6)
