"""
Read telemetry from PostgreSQL and turn it into the records the ML modules understand.

This is the only ML file that touches the database. The functions never decide who may see the data:
callers must first find the inventory position through the scope helpers (backend/tunisovereign_core/scope.py).
"""
from datetime import timedelta
from typing import List, Tuple

from backend.tunisovereign_core.models import MedicationInventory, TelemetryReading

from .records import DISPENSED, PRESCRIPTIONS, REQUIRED_METRICS, STOCK, HourlyRecord, make_hourly_records

MAX_LOOKBACK_HOURS = 24 * 30  # never read more than 30 days in one call


def load_hourly_records(inventory: MedicationInventory, lookback_hours: int) -> Tuple[List[HourlyRecord], int]:
    """
    Hourly records of one medication position for the last ``lookback_hours`` hours before its newest reading.

    We count back from the newest reading (not from "now") because the data is simulated and may be older
    than the current time. Returns (records, skipped_rows).
    """
    lookback_hours = max(1, min(int(lookback_hours), MAX_LOOKBACK_HOURS))

    newest = inventory.last_reading_at
    if newest is None:
        newest_row = (
            TelemetryReading.objects.filter(inventory=inventory, metric_type__in=REQUIRED_METRICS)
            .order_by("-timestamp")
            .values_list("timestamp", flat=True)
            .first()
        )
        if newest_row is None:
            return [], 0
        newest = newest_row

    rows = TelemetryReading.objects.filter(
        inventory=inventory,
        metric_type__in=REQUIRED_METRICS,
        timestamp__gt=newest - timedelta(hours=lookback_hours),
        timestamp__lte=newest,
    ).values_list("timestamp", "metric_type", "value")

    readings = [(inventory.node_code, timestamp, metric, value) for timestamp, metric, value in rows]
    return make_hourly_records(readings)


def demand_history(records: List[HourlyRecord]) -> List[Tuple[object, float]]:
    """The (timestamp, dispensed_units) pairs the forecasting module needs."""
    return [(record.timestamp, record.dispensed_units) for record in records]


# Re-exported so the tool code only has to import from one place.
__all__ = ["load_hourly_records", "demand_history", "DISPENSED", "PRESCRIPTIONS", "STOCK"]
