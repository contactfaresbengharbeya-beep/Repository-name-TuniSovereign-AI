"""Unit tests for the anomaly detector. No database needed: the data is built in memory."""
import math
from datetime import timedelta

import pytest

from backend.tunisovereign_core.ml.anomaly_detection import DetectorSettings, MedicationAnomalyDetector
from backend.tunisovereign_core.ml.records import InsufficientDataError, InvalidInputError, make_hourly_records

from .week2_helpers import START, make_records


def trained_detector(records, **settings):
    return MedicationAnomalyDetector(DetectorSettings(**settings)).fit(records)


# ----------------------------------------------------------------------------- building clean records
def test_invalid_and_incomplete_rows_are_skipped():
    hour = START
    readings = [
        ("N1", hour, "STOCK_LEVEL", 100.0),
        ("N1", hour, "DISPENSED_UNITS", 4.0),
        ("N1", hour, "RX_COUNT", 2.0),                       # complete hour -> kept
        ("N1", hour + timedelta(hours=1), "STOCK_LEVEL", 96.0),
        ("N1", hour + timedelta(hours=1), "DISPENSED_UNITS", 3.0),  # RX_COUNT missing -> hour skipped
        ("N1", hour + timedelta(hours=2), "STOCK_LEVEL", float("nan")),   # invalid number
        ("N1", hour + timedelta(hours=2), "DISPENSED_UNITS", -5.0),       # negative number
        ("N1", hour + timedelta(hours=2), "RX_COUNT", "many"),            # text instead of number
        ("N1", hour, "COLD_CHAIN_TEMP", 5.0),                # metric this model does not use -> ignored silently
    ]
    records, skipped = make_hourly_records(readings)
    assert len(records) == 1 and records[0].dispensed_units == 4.0
    assert skipped == 4


# ----------------------------------------------------------------------------- detecting problems
def test_a_consumption_spike_is_flagged_with_an_explanation():
    records = make_records(hours=120, spike_at=100)
    results = trained_detector(records).score(records)
    spike = next(r for r in results if r.timestamp == START + timedelta(hours=100))

    assert spike.is_unusual
    assert spike.kind_hint == "UNUSUAL_CONSUMPTION"
    assert "times the" in spike.explanation  # tells us how many times above normal it was
    assert spike.observed["dispensed_units"] == 40.0
    assert spike.anomaly_score > 0.5


def test_unexpected_stock_loss_is_flagged():
    # Stock falls by 30 extra units in one hour while dispensing stays normal.
    records = make_records(hours=120, stock_loss_at=100, stock_loss=30.0)
    results = trained_detector(records).score(records)
    loss_hour = next(r for r in results if r.timestamp == START + timedelta(hours=100))

    assert loss_hour.is_unusual
    assert loss_hour.kind_hint == "UNEXPECTED_STOCK_DEPLETION"
    assert "more than dispensing explains" in loss_hour.explanation


def test_stock_loss_is_caught_even_if_training_never_saw_one():
    """
    Regression test for a blind spot found by our own evaluation: IsolationForest cannot learn from a
    feature that never varies in training. The stock-balance rule must cover this case.
    """
    clean_training = make_records(hours=120)  # no stock loss at all
    detector = trained_detector(clean_training)

    # Choose an hour that the forest does NOT already flag on the clean data, so that only the loss can matter.
    flagged_on_clean_data = {r.timestamp for r in detector.score(clean_training) if r.is_unusual}
    loss_index = next(i for i in range(60, 120) if START + timedelta(hours=i) not in flagged_on_clean_data)

    with_loss = make_records(hours=120, stock_loss_at=loss_index, stock_loss=30.0)  # same data + one 30-unit loss
    results = detector.score(with_loss)
    loss_hour = next(r for r in results if r.timestamp == START + timedelta(hours=loss_index))

    assert loss_hour.is_unusual and loss_hour.kind_hint == "UNEXPECTED_STOCK_DEPLETION"
    assert loss_hour.detected_by == "stock_balance_rule"
    assert "30" in loss_hour.explanation  # the size of the unexplained loss is stated
    # Hours without a loss are not flagged by the rule.
    assert not any(r.detected_by == "stock_balance_rule" for r in results if r is not loss_hour)


def test_when_both_checks_fire_the_explanation_mentions_the_stock_loss_too():
    # One hour with a consumption spike AND a 30-unit stock loss: the forest flags the spike, the rule flags the loss.
    records = make_records(hours=120, spike_at=100, stock_loss_at=100, stock_loss=30.0)
    # Train on the same window (this is how the MCP tool works), so the spike is part of what the forest has seen.
    results = trained_detector(records).score(records)
    hour = next(r for r in results if r.timestamp == START + timedelta(hours=100))

    assert hour.detected_by == "both"
    assert "times the" in hour.explanation  # the consumption spike (main reason)
    assert "In addition, stock fell by about 30" in hour.explanation  # the stock loss is not hidden


def test_small_stock_differences_do_not_trigger_the_rule():
    records = make_records(hours=120, stock_loss_at=100, stock_loss=0.5)  # half a unit = rounding noise
    results = trained_detector(make_records(hours=120)).score(records)
    assert not any(r.detected_by == "stock_balance_rule" for r in results)


def test_rule_threshold_is_configurable():
    records = make_records(hours=120, stock_loss_at=100, stock_loss=6.0)  # 6 units is about 2x the normal hour
    strict = trained_detector(make_records(hours=120), stock_loss_ratio_threshold=1.5).score(records)
    relaxed = trained_detector(make_records(hours=120), stock_loss_ratio_threshold=50.0).score(records)
    rule_fired = ("stock_balance_rule", "both")  # "both" = the rule AND the forest flagged the hour
    assert any(r.detected_by in rule_fired for r in strict)
    assert not any(r.detected_by in rule_fired for r in relaxed)


def test_normal_hours_are_mostly_not_flagged():
    records = make_records(hours=200)  # nothing unusual inside
    results = trained_detector(records, contamination=0.02).score(records)
    flagged_share = sum(r.is_unusual for r in results) / len(results)
    assert flagged_share <= 0.05  # about 2 % are flagged by design, never a large part


def test_unusual_hours_get_higher_scores_than_normal_hours():
    records = make_records(hours=120, spike_at=100)
    results = trained_detector(records).score(records)
    normal_scores = [r.anomaly_score for r in results if not r.is_unusual]
    unusual_scores = [r.anomaly_score for r in results if r.is_unusual]
    assert min(unusual_scores) > max(normal_scores)


def test_results_never_claim_fraud():
    records = make_records(hours=120, spike_at=100)
    for result in trained_detector(records).score(records):
        text = (result.explanation + result.kind_hint).lower()
        assert "fraud" not in text and "theft" not in text and "illegal" not in text


def test_same_data_gives_the_same_scores():
    records = make_records(hours=120, spike_at=100)
    first = [r.anomaly_score for r in trained_detector(records).score(records)]
    second = [r.anomaly_score for r in trained_detector(records).score(records)]
    assert first == second  # fixed random_state makes the model repeatable


def test_result_can_be_turned_into_plain_json_data():
    records = make_records(hours=120, spike_at=100)
    data = trained_detector(records).score(records)[100].to_dict()
    assert set(data) == {
        "node_code", "timestamp", "anomaly_score", "is_unusual", "kind_hint", "explanation", "observed", "detected_by",
    }
    assert isinstance(data["timestamp"], str) and math.isfinite(data["anomaly_score"])


# ----------------------------------------------------------------------------- invalid inputs and missing data
def test_too_little_training_data_is_refused_with_a_clear_message():
    with pytest.raises(InsufficientDataError, match="at least 48"):
        trained_detector(make_records(hours=20))


def test_empty_training_data_is_refused():
    with pytest.raises(InsufficientDataError):
        trained_detector([])


@pytest.mark.parametrize("bad_setting", [
    {"contamination": 0}, {"contamination": 0.9}, {"contamination": "high"}, {"n_estimators": 3}, {"min_training_rows": 2},
    {"stock_loss_ratio_threshold": 0}, {"stock_loss_ratio_threshold": "big"},
])
def test_bad_settings_are_rejected(bad_setting):
    with pytest.raises(InvalidInputError):
        MedicationAnomalyDetector(DetectorSettings(**bad_setting))


def test_scoring_before_training_is_an_error():
    with pytest.raises(InvalidInputError, match="not been trained"):
        MedicationAnomalyDetector().score(make_records(hours=60))


def test_records_must_be_hourly_record_objects():
    with pytest.raises(InvalidInputError):
        MedicationAnomalyDetector().fit([{"dispensed_units": 3}] * 60)
    detector = trained_detector(make_records(hours=60))
    with pytest.raises(InvalidInputError):
        detector.score("not a list")


def test_positions_not_seen_in_training_are_skipped_not_guessed():
    detector = trained_detector(make_records(hours=60, node="KNOWN-NODE"))
    stranger = make_records(hours=10, node="OTHER-NODE")
    assert detector.score(stranger) == []


def test_a_missing_previous_hour_does_not_create_a_fake_stock_loss():
    # Remove one hour: the stock difference between the two remaining neighbours is NOT a one-hour loss.
    records = make_records(hours=120)
    gap_records = [r for r in records if r.timestamp != START + timedelta(hours=60)]
    results = trained_detector(gap_records).score(gap_records)
    after_gap = next(r for r in results if r.timestamp == START + timedelta(hours=61))
    assert not (after_gap.is_unusual and after_gap.kind_hint == "UNEXPECTED_STOCK_DEPLETION")
