"""Small helpers that build SYNTHETIC hourly data for the Week 2 tests (kept simple on purpose)."""
import random
from datetime import datetime, timedelta, timezone

from django.utils import timezone as django_timezone

from backend.tunisovereign_core.ml.records import HourlyRecord
from backend.tunisovereign_core.models import TelemetryReading

START = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)


def make_records(hours=120, node="TEST-NODE-01", spike_at=None, spike_units=40.0, stock_loss_at=None, stock_loss=30.0, seed=1):
    """
    A quiet position that dispenses about 3 units per hour.
    ``spike_at`` = index of an hour with a consumption spike; ``stock_loss_at`` = index of an hour where
    stock disappears without being dispensed.
    """
    rng = random.Random(seed)
    stock = 2000.0
    records = []
    for index in range(hours):
        dispensed = max(1.0, round(rng.gauss(3, 1)))
        if index == spike_at:
            dispensed = spike_units
        stock -= dispensed
        if index == stock_loss_at:
            stock -= stock_loss
        records.append(HourlyRecord(
            node_code=node, timestamp=START + timedelta(hours=index), dispensed_units=dispensed,
            rx_count=max(1.0, round(dispensed / 2)), stock_level=stock,
        ))
    return records


def constant_history(hours, units_per_hour, start=START):
    """(timestamp, dispensed) pairs with the same demand every hour."""
    return [(start + timedelta(hours=i), float(units_per_hour)) for i in range(hours)]


def add_history(inventory, hours=72, units_per_hour=5.0, current_stock=None, spike_at=None, spike_units=60.0, seed=3):
    """
    Store hourly telemetry for an inventory position in the test database and set its current stock.
    The newest reading is one hour ago. Returns the time of the newest reading.
    """
    rng = random.Random(seed)
    newest = django_timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    rows = []
    stock = (current_stock if current_stock is not None else inventory.current_stock_units) + units_per_hour * hours
    for index in range(hours):
        timestamp = newest - timedelta(hours=hours - 1 - index)
        dispensed = max(0.0, round(rng.gauss(units_per_hour, 0.5)))
        if index == spike_at:
            dispensed = spike_units
        stock -= dispensed
        rows.append((timestamp, "DISPENSED_UNITS", dispensed))
        rows.append((timestamp, "RX_COUNT", max(0.0, round(dispensed / 2))))
        rows.append((timestamp, "STOCK_LEVEL", max(0.0, stock)))
    TelemetryReading.objects.bulk_create([
        TelemetryReading(inventory=inventory, timestamp=ts, metric_type=metric, value=value) for ts, metric, value in rows
    ])
    final_stock = current_stock if current_stock is not None else inventory.current_stock_units
    inventory.current_stock_units = float(final_stock)
    inventory.last_reading_at = newest
    inventory.save(update_fields=["current_stock_units", "last_reading_at"])
    return newest
