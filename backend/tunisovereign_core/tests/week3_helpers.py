"""Small helpers for the Week 3 tests. All data is SYNTHETIC and lives only in the throw-away test database."""
from datetime import timedelta

from django.utils import timezone

from .week2_helpers import add_history


def prepare_metformin_scenario(world):
    """Kasserine pharmacy runs low (3 days of cover), Kasserine hospital has plenty (40 days), Sfax is comfortable."""
    add_history(world.inv.kas1_met, hours=72, units_per_hour=5.0, current_stock=360)
    add_history(world.inv.kas2_met, hours=72, units_per_hour=5.0, current_stock=4800)
    add_history(world.inv.sfa_met, hours=72, units_per_hour=5.0, current_stock=1800)


def sample_recommendation(**changes) -> dict:
    """A valid recommendation between the two Kasserine facilities of the `world` fixture."""
    recommendation = {
        "medication": "Metformin",
        "from_facility": "KAS-HOP-01",
        "to_facility": "KAS-PHA-01",
        "units": 1320,
        "recommended_at": (timezone.now() - timedelta(minutes=1)).isoformat(),
    }
    recommendation.update(changes)
    return recommendation
