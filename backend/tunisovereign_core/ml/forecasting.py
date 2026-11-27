"""
Medication shortage forecasting (Week 2) — a simple, explainable statistical method. No deep learning.

THE FORMULA
-----------
1. Look at the observed hourly dispensing of the last ``window_hours`` hours (default 168 = 7 days).
2. Daily demand  = average dispensed units per recorded hour x 24.
3. Trend (optional): if we have at least 5 FULL days, fit a straight line through the daily totals.
   Its slope says how many units per day the demand is growing or shrinking. With fewer days we assume a
   flat demand (and we say so). The default window (7 days) is long enough to reach this requirement;
   a shorter window such as 72 hours (3 days) can never contain 5 full days, so it never uses a trend.
4. Future demand for each day d = 1..horizon is  (last fitted daily demand + slope x d),
   never below 0 and never above 3x today's level (a safety cap against wild extrapolation).
5. Depletion: take today's stock and subtract the projected demand day by day. The day the stock reaches
   zero gives ``days_remaining``.
6. Risk level from ``days_remaining``:  CRITICAL <= 3 days,  HIGH <= 7 days,  MEDIUM <= horizon,  else LOW.

ASSUMPTIONS (always returned with the result)
---------------------------------------------
* No new delivery arrives during the forecast (we have no delivery plan data).
* The future behaves like the recent past. Epidemics or holidays are not modelled.
* Observed data and forecast values are kept apart in the output: ``observed`` vs ``forecast``.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

import numpy as np

from .records import InvalidInputError, is_valid_number

STATUS_OK = "OK"
STATUS_INSUFFICIENT = "INSUFFICIENT_DATA"

RISK_CRITICAL, RISK_HIGH, RISK_MEDIUM, RISK_LOW, RISK_UNKNOWN = "CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"

ASSUMPTIONS = [
    "No new delivery arrives during the forecast period (delivery plans are not available).",
    "Future demand behaves like the recent observed demand; epidemics and holidays are not modelled.",
    "This is an estimate, not an observation. Treat it as decision support for a human planner.",
]


@dataclass
class ForecastSettings:
    horizon_days: int = 14  # how far ahead we estimate demand
    # 7 days, so the default window can contain the 5 full days that a trend needs (see min_days_for_trend).
    window_hours: int = 24 * 7  # how much recent history we average
    min_hours: int = 24  # fewer recorded hours than this is not enough to forecast
    critical_days: float = 3.0  # risk thresholds (see the formula above)
    high_days: float = 7.0
    min_days_for_trend: int = 5  # full days needed before we use a trend

    def validate(self) -> None:
        if not isinstance(self.horizon_days, int) or not 1 <= self.horizon_days <= 90:
            raise InvalidInputError("horizon_days must be a whole number between 1 and 90.")
        if not isinstance(self.window_hours, int) or not 24 <= self.window_hours <= 24 * 30:
            raise InvalidInputError("window_hours must be a whole number between 24 and 720.")
        if not isinstance(self.min_hours, int) or not 1 <= self.min_hours <= self.window_hours:
            raise InvalidInputError("min_hours must be between 1 and window_hours.")
        if not 0 < self.critical_days <= self.high_days:
            raise InvalidInputError("critical_days must be above 0 and not larger than high_days.")


@dataclass
class ForecastResult:
    status: str
    risk_level: str
    observed: Dict[str, object]  # facts we measured
    forecast: Dict[str, object]  # estimates we calculated
    explanation: List[str] = field(default_factory=list)
    assumptions: List[str] = field(default_factory=lambda: list(ASSUMPTIONS))

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "risk_level": self.risk_level,
            "observed": self.observed,
            "forecast": self.forecast,
            "explanation": self.explanation,
            "assumptions": self.assumptions,
        }


def estimate_daily_demand(history: List[Tuple[datetime, float]], window_hours: int = 72) -> Optional[float]:
    """Average daily demand from the last ``window_hours`` hours, or None when there is no history."""
    window = _recent_window(history, window_hours)
    if not window:
        return None
    return sum(units for _, units in window) / len(window) * 24


def _recent_window(history, window_hours):
    """Keep only the hours that fall inside the window that ends at the newest record."""
    if not history:
        return []
    ordered = sorted(history, key=lambda pair: pair[0])
    newest = ordered[-1][0]
    start = newest - timedelta(hours=window_hours)
    return [(ts, units) for ts, units in ordered if ts > start]


def _full_day_totals(window) -> List[float]:
    """Total demand of every day that has at least 22 recorded hours (partial days would look like a drop)."""
    per_day: Dict[object, List[float]] = {}
    for timestamp, units in window:
        per_day.setdefault(timestamp.date(), []).append(units)
    return [sum(values) for _, values in sorted(per_day.items()) if len(values) >= 22]


def _check_inputs(history, current_stock, stock_as_of) -> None:
    if not isinstance(history, list):
        raise InvalidInputError("history must be a list of (timestamp, dispensed_units) pairs.")
    for item in history:
        if not (isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], datetime) and is_valid_number(item[1])):
            raise InvalidInputError("Every history item must be (datetime, non-negative number).")
    if not is_valid_number(current_stock):
        raise InvalidInputError("current_stock must be a finite number that is not negative.")
    if stock_as_of is not None and not isinstance(stock_as_of, datetime):
        raise InvalidInputError("stock_as_of must be a datetime or None.")


def _estimate_trend(window, daily_demand: float, settings: ForecastSettings):
    """
    Step 2: is demand growing or shrinking? Returns (slope, starting_demand, trend_used, explanation_line).

    With enough FULL days we fit a straight line through the daily totals; its slope is the change in
    units per day. Otherwise we assume flat demand and say so.
    """
    day_totals = _full_day_totals(window)
    if len(day_totals) < settings.min_days_for_trend:
        note = (
            f"Only {len(day_totals)} full days are available (need {settings.min_days_for_trend}), "
            "so demand is assumed flat (no trend)."
        )
        return 0.0, daily_demand, False, note

    days = np.arange(len(day_totals))
    slope, intercept = np.polyfit(days, day_totals, 1)
    slope = float(slope)
    # The fitted demand of the LAST full day is where the projection starts.
    starting_demand = max(0.0, float(intercept + slope * (len(day_totals) - 1)))
    note = f"Trend from {len(day_totals)} full days: demand changes by {slope:+.1f} units/day each day."
    return slope, starting_demand, True, note


def _project_daily_demand(starting_demand: float, slope: float, daily_demand: float, horizon_days: int) -> List[float]:
    """Step 3: expected demand for each future day, never below 0 and never above 3x today's level."""
    cap = 3 * max(daily_demand, 0.0)
    return [min(max(0.0, starting_demand + slope * day), cap) for day in range(1, horizon_days + 1)]


def _days_until_empty(current_stock: float, daily_projection: List[float], horizon_days: int):
    """
    Step 4: subtract the projected demand from the stock day by day.
    Returns (days_remaining, stock_left_after_horizon). days_remaining is None when no demand is expected.
    """
    stock_left = float(current_stock)
    for day_number, demand_today in enumerate(daily_projection, start=1):
        if demand_today > 0 and stock_left - demand_today <= 0:
            # The stock runs out during this day: count the full days before it plus a fraction of this day.
            return (day_number - 1) + stock_left / demand_today, stock_left
        stock_left -= demand_today

    if daily_projection[-1] > 0:
        # Not empty inside the horizon: keep going with the last daily demand.
        return horizon_days + stock_left / daily_projection[-1], stock_left
    return None, stock_left


def _risk_level(days_remaining: float, settings: ForecastSettings) -> str:
    """Step 5: translate days remaining into a risk level (see the formula at the top of the file)."""
    if days_remaining <= settings.critical_days:
        return RISK_CRITICAL
    if days_remaining <= settings.high_days:
        return RISK_HIGH
    if days_remaining <= settings.horizon_days:
        return RISK_MEDIUM
    return RISK_LOW


def forecast_shortage(
    history: List[Tuple[datetime, float]],
    current_stock: float,
    stock_as_of: Optional[datetime],
    settings: Optional[ForecastSettings] = None,
) -> ForecastResult:
    """Estimate demand and the shortage risk. ``history`` is a list of (hour timestamp, units dispensed)."""
    settings = settings or ForecastSettings()
    settings.validate()
    _check_inputs(history, current_stock, stock_as_of)

    window = _recent_window(history, settings.window_hours)
    observed = {
        "current_stock": float(current_stock),
        "stock_as_of": stock_as_of.isoformat() if stock_as_of else None,
        "hours_of_history_used": len(window),
    }

    # --- Not enough data: say so, do not invent numbers.
    if len(window) < settings.min_hours or stock_as_of is None:
        return ForecastResult(
            status=STATUS_INSUFFICIENT,
            risk_level=RISK_UNKNOWN,
            observed=observed,
            forecast={"horizon_days": settings.horizon_days},
            explanation=[
                f"Only {len(window)} recorded hours are available; at least {settings.min_hours} are needed "
                "(and a known stock reading time). No forecast was produced."
            ],
        )

    # --- Step 1: daily demand from the recent average.
    average_per_hour = sum(units for _, units in window) / len(window)
    daily_demand = average_per_hour * 24
    explanation = [
        f"Observed: {len(window)} recorded hours, average {average_per_hour:.2f} units/hour, "
        f"so daily demand is about {daily_demand:.1f} units/day.",
    ]

    # --- Step 2: trend, only when there are enough full days.
    slope, starting_demand, trend_used, trend_note = _estimate_trend(window, daily_demand, settings)
    explanation.append(trend_note)

    # --- Step 3: projected demand day by day, with the safety cap.
    daily_projection = _project_daily_demand(starting_demand, slope, daily_demand, settings.horizon_days)
    horizon_demand = sum(daily_projection)

    # --- Step 4: when does the stock reach zero?
    days_remaining, stock_left = _days_until_empty(current_stock, daily_projection, settings.horizon_days)

    # --- Step 5: risk level and the sentence that explains it.
    if days_remaining is None:
        risk = RISK_LOW
        explanation.append("No demand was observed, so the stock is not expected to run out.")
        depletion_date = None
    else:
        depletion_date = (stock_as_of + timedelta(days=days_remaining)).date().isoformat()
        risk = _risk_level(days_remaining, settings)
        explanation.append(
            f"Stock of {current_stock:.0f} units lasts about {days_remaining:.1f} days at this demand "
            f"(estimated empty around {depletion_date}) -> risk {risk}."
        )

    # --- Extra signal: is the last day much busier than the days before it?
    demand_ratio = _recent_vs_earlier_ratio(window)

    forecast = {
        "horizon_days": settings.horizon_days,
        "daily_demand_estimate": round(daily_demand, 2),
        "trend_units_per_day_change": round(slope, 3),
        "trend_used": trend_used,
        "estimated_demand_over_horizon": round(horizon_demand, 1),
        "days_remaining": None if days_remaining is None else round(days_remaining, 1),
        "estimated_depletion_date": depletion_date,
        "stock_after_horizon": round(max(0.0, stock_left), 1),
        "shortage_within_horizon": days_remaining is not None and days_remaining <= settings.horizon_days,
        "recent_vs_earlier_demand_ratio": demand_ratio,
    }
    return ForecastResult(status=STATUS_OK, risk_level=risk, observed=observed, forecast=forecast, explanation=explanation)


def demand_change_ratio(history: List[Tuple[datetime, float]], window_hours: int = 72) -> Optional[float]:
    """Is demand in the newest 24 hours higher (>1) or lower (<1) than before? None when there is too little data."""
    return _recent_vs_earlier_ratio(_recent_window(history, window_hours))


def _recent_vs_earlier_ratio(window) -> Optional[float]:
    """Average hourly demand of the newest 24 hours divided by the average of the hours before. None if unknown."""
    if len(window) < 48:
        return None
    recent = [units for _, units in window[-24:]]
    earlier = [units for _, units in window[:-24]]
    earlier_average = sum(earlier) / len(earlier)
    if earlier_average <= 0:
        return None
    return round((sum(recent) / len(recent)) / earlier_average, 2)
