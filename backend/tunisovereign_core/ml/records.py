"""
Building blocks shared by the Week 2 ML modules (no Django here, so everything is easy to test).

The telemetry table stores one row per (medication position, hour, metric). The ML code works with one
"HourlyRecord" per position and hour, so the first job is to group the metric rows together and throw away
anything that is invalid. We never train on invalid records.
"""
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Iterable, List, Tuple

# The three metrics every hourly record needs (names match TelemetryReading.MetricType).
STOCK = "STOCK_LEVEL"
DISPENSED = "DISPENSED_UNITS"
PRESCRIPTIONS = "RX_COUNT"
REQUIRED_METRICS = (STOCK, DISPENSED, PRESCRIPTIONS)


class InvalidInputError(ValueError):
    """The caller gave us something we cannot use (wrong type, out of range, ...)."""


class InsufficientDataError(ValueError):
    """There is not enough clean data to do the calculation honestly."""


@dataclass
class HourlyRecord:
    """Everything we know about one medication position during one hour."""

    node_code: str
    timestamp: datetime
    dispensed_units: float  # units handed out during the hour (observed)
    rx_count: float  # number of prescriptions dispensed during the hour (observed)
    stock_level: float  # stock at the end of the hour (observed)
    # Only used when we evaluate the model on SYNTHETIC data that comes with known answers.
    # In real use these stay empty/False.
    label_kind: str = ""

    @property
    def label_is_anomaly(self) -> bool:
        return self.label_kind != ""


def is_valid_number(value) -> bool:
    """True for a real, finite, non-negative number (NaN, infinity, negatives and text are rejected)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value >= 0


def make_hourly_records(readings: Iterable[Tuple[str, datetime, str, float]]) -> Tuple[List[HourlyRecord], int]:
    """
    Turn raw metric rows into HourlyRecords.

    ``readings`` is a list of (node_code, timestamp, metric_type, value).
    Returns (records, skipped) where ``skipped`` counts the rows we ignored because they were invalid or
    because the hour was incomplete (one of the three required metrics was missing).
    Records are sorted by node and time.
    """
    skipped = 0
    hours: Dict[Tuple[str, datetime], Dict[str, float]] = {}

    for node_code, timestamp, metric_type, value in readings:
        if metric_type not in REQUIRED_METRICS:
            continue  # other metrics (cold chain, ...) are not used by these models
        if not isinstance(timestamp, datetime) or not is_valid_number(value):
            skipped += 1
            continue
        hours.setdefault((node_code, timestamp), {})[metric_type] = float(value)

    records = []
    for (node_code, timestamp), metrics in sorted(hours.items()):
        if len(metrics) < len(REQUIRED_METRICS):
            skipped += 1  # incomplete hour: we do not guess the missing numbers
            continue
        records.append(
            HourlyRecord(
                node_code=node_code,
                timestamp=timestamp,
                dispensed_units=metrics[DISPENSED],
                rx_count=metrics[PRESCRIPTIONS],
                stock_level=metrics[STOCK],
            )
        )
    return records, skipped
