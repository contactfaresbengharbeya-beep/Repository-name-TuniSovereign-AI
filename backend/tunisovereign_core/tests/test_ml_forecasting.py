"""Unit tests for the forecasting formula. No database needed. Numbers are chosen so the maths is easy to check by hand."""
from datetime import timedelta

import pytest

from backend.tunisovereign_core.ml.forecasting import (
    ForecastSettings,
    demand_change_ratio,
    estimate_daily_demand,
    forecast_shortage,
)
from backend.tunisovereign_core.ml.records import InvalidInputError

from .week2_helpers import START, constant_history

AS_OF = START + timedelta(hours=71)  # time of the stock reading = newest history hour


def forecast(stock, hours=72, per_hour=5.0, **settings):
    return forecast_shortage(constant_history(hours, per_hour), stock, AS_OF, ForecastSettings(**settings))


# ----------------------------------------------------------------------------- the calculation
def test_days_remaining_is_stock_divided_by_daily_demand():
    result = forecast(stock=1200)  # 5 units/hour x 24 = 120 per day -> 1200 / 120 = 10 days
    assert result.status == "OK"
    assert result.forecast["daily_demand_estimate"] == 120.0
    assert result.forecast["days_remaining"] == 10.0
    assert result.forecast["estimated_depletion_date"] == (AS_OF + timedelta(days=10)).date().isoformat()


def test_demand_over_the_horizon_is_daily_demand_times_days():
    result = forecast(stock=1200, horizon_days=7)
    assert result.forecast["estimated_demand_over_horizon"] == 840.0  # 120 x 7
    assert result.forecast["stock_after_horizon"] == 360.0            # 1200 - 840
    assert result.forecast["shortage_within_horizon"] is False


@pytest.mark.parametrize("stock, expected_risk", [
    (240, "CRITICAL"),   # 2 days
    (600, "HIGH"),       # 5 days
    (1200, "MEDIUM"),    # 10 days (inside the 14-day horizon)
    (5000, "LOW"),       # about 41 days
])
def test_risk_levels(stock, expected_risk):
    assert forecast(stock=stock).risk_level == expected_risk


def test_empty_stock_is_critical_with_zero_days():
    result = forecast(stock=0)
    assert result.risk_level == "CRITICAL" and result.forecast["days_remaining"] == 0.0


def test_no_demand_means_no_depletion_date():
    result = forecast(stock=500, per_hour=0.0)
    assert result.risk_level == "LOW"
    assert result.forecast["days_remaining"] is None and result.forecast["estimated_depletion_date"] is None


def test_observed_values_and_forecast_values_are_kept_apart():
    data = forecast(stock=1200).to_dict()
    assert data["observed"]["current_stock"] == 1200.0 and data["observed"]["hours_of_history_used"] == 72
    assert "days_remaining" in data["forecast"] and "days_remaining" not in data["observed"]
    assert any("No new delivery" in text for text in data["assumptions"])
    assert data["explanation"]  # the calculation is explained step by step


# ----------------------------------------------------------------------------- trend
def seven_days_with_growing_demand():
    """Day 0 = 100 units, day 1 = 110, ... day 6 = 160 (spread evenly over 24 hours)."""
    history = []
    for day in range(7):
        for hour in range(24):
            history.append((START + timedelta(days=day, hours=hour), (100 + 10 * day) / 24))
    return history


def test_trend_is_used_when_there_are_enough_full_days():
    as_of = START + timedelta(days=6, hours=23)
    result = forecast_shortage(seven_days_with_growing_demand(), 3000, as_of, ForecastSettings(window_hours=24 * 7, horizon_days=7))
    assert result.forecast["trend_used"] is True
    assert result.forecast["trend_units_per_day_change"] == pytest.approx(10.0, abs=0.2)
    # Growing demand: more than 7 days at today's 160/day would be 1120.
    assert result.forecast["estimated_demand_over_horizon"] > 1120


def test_default_window_is_long_enough_for_the_documented_trend_rule():
    """The docs say a trend needs 5 full days, so the default window must be able to contain 5 full days."""
    settings = ForecastSettings()
    assert settings.window_hours >= 24 * settings.min_days_for_trend
    assert settings.window_hours == 168  # 7 days


def test_default_settings_use_the_trend_when_seven_days_exist():
    as_of = START + timedelta(days=6, hours=23)
    result = forecast_shortage(seven_days_with_growing_demand(), 3000, as_of)  # no settings given: all defaults
    assert result.forecast["trend_used"] is True
    assert result.forecast["trend_units_per_day_change"] == pytest.approx(10.0, abs=0.2)
    assert any("Trend from" in line for line in result.explanation)


def test_a_72_hour_window_can_never_use_a_trend():
    as_of = START + timedelta(days=6, hours=23)
    result = forecast_shortage(seven_days_with_growing_demand(), 3000, as_of, ForecastSettings(window_hours=72))
    assert result.forecast["trend_used"] is False and result.forecast["trend_units_per_day_change"] == 0.0
    assert any("assumed flat" in line for line in result.explanation)


def test_flat_demand_is_assumed_when_history_is_short_and_we_say_so():
    result = forecast(stock=1200, hours=72)  # only 3 days
    assert result.forecast["trend_used"] is False
    assert any("flat" in line for line in result.explanation)


def test_projection_is_capped_at_three_times_todays_demand():
    # A very steep rise must not explode: demand per day is limited to 3x the observed daily demand.
    history = []
    for day in range(7):
        for hour in range(24):
            history.append((START + timedelta(days=day, hours=hour), (10 if day < 6 else 500) / 24))
    as_of = START + timedelta(days=6, hours=23)
    result = forecast_shortage(history, 100000, as_of, ForecastSettings(window_hours=24 * 7, horizon_days=10))
    daily = result.forecast["daily_demand_estimate"]
    assert result.forecast["estimated_demand_over_horizon"] <= 10 * 3 * daily + 0.1


def test_demand_change_ratio_detects_a_busier_last_day():
    quiet = [(START + timedelta(hours=i), 2.0) for i in range(48)]
    busy = [(START + timedelta(hours=48 + i), 6.0) for i in range(24)]
    assert demand_change_ratio(quiet + busy, window_hours=72) == pytest.approx(3.0)
    assert demand_change_ratio(quiet[:30], window_hours=72) is None  # too little data -> no ratio, no guess


# ----------------------------------------------------------------------------- missing data and invalid input
def test_too_little_history_gives_insufficient_data_and_no_numbers():
    result = forecast_shortage(constant_history(10, 5.0), 1000, AS_OF, ForecastSettings())
    assert result.status == "INSUFFICIENT_DATA" and result.risk_level == "UNKNOWN"
    assert "days_remaining" not in result.forecast
    assert "No forecast was produced" in result.explanation[0]


def test_missing_stock_time_gives_insufficient_data():
    result = forecast_shortage(constant_history(72, 5.0), 1000, None, ForecastSettings())
    assert result.status == "INSUFFICIENT_DATA"


def test_only_the_recent_window_is_used():
    old_busy = [(START + timedelta(hours=i), 50.0) for i in range(100)]
    recent_quiet = [(START + timedelta(hours=100 + i), 1.0) for i in range(72)]
    assert estimate_daily_demand(old_busy + recent_quiet, window_hours=72) == pytest.approx(24.0)
    assert estimate_daily_demand([], 72) is None


@pytest.mark.parametrize("stock", [-1, float("nan"), float("inf"), "100", None])
def test_bad_stock_values_are_rejected(stock):
    with pytest.raises(InvalidInputError):
        forecast_shortage(constant_history(72, 5.0), stock, AS_OF)


@pytest.mark.parametrize("history", [
    "not a list", [(START, -3.0)], [(START, float("nan"))], [("not a date", 3.0)], [START],
])
def test_bad_history_is_rejected(history):
    with pytest.raises(InvalidInputError):
        forecast_shortage(history, 100.0, AS_OF)


@pytest.mark.parametrize("bad_setting", [
    {"horizon_days": 0}, {"horizon_days": 91}, {"horizon_days": 7.5}, {"window_hours": 12},
    {"critical_days": 10.0, "high_days": 7.0}, {"min_hours": 0},
])
def test_bad_settings_are_rejected(bad_setting):
    with pytest.raises(InvalidInputError):
        forecast(stock=100, **bad_setting)
