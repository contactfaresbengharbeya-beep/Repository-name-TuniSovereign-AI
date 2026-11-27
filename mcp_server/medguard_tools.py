"""
The five Tunihara-MedGuard tools (Week 2), written as plain Python functions.

Why plain functions? They are easy to read and easy to test. ``mcp_server/tunisovereign_mcp.py`` registers
them with FastMCP so that an AI agent can call them.

RULES FOR EVERY TOOL
--------------------
* The first argument is ``user``: the account the tool runs as. Data is limited with the SAME scope rules as
  the REST/GraphQL/gRPC layers (COOP_MEMBER = own facility, REGIONAL_AUDITOR = own governorate,
  NATIONAL_ADMIN and AGENT_SERVICE = everything).
* All input is checked. Mistakes return {"ok": False, "error": "..."} with an understandable message.
* We never invent numbers: when data is missing the tool says so.
* No patient information is ever returned (the tools only look at stock and aggregated telemetry).
"""
import logging
import re
from functools import wraps
from typing import List

from backend.tunisovereign_core.constants import GOVERNORATES
from backend.tunisovereign_core.ml.anomaly_detection import (
    DISCLAIMER,
    DetectorSettings,
    MedicationAnomalyDetector,
)
from backend.tunisovereign_core.ml.db_data import demand_history, load_hourly_records
from backend.tunisovereign_core.ml.forecasting import (
    ForecastSettings,
    demand_change_ratio,
    estimate_daily_demand,
    forecast_shortage,
)
from backend.tunisovereign_core.ml.records import InsufficientDataError, InvalidInputError
from backend.tunisovereign_core.models import MedicationInventory
from backend.tunisovereign_core.scope import scoped
from backend.tunisovereign_core.telemetry_ingest import NODE_CODE_RE

logger = logging.getLogger(__name__)

MAX_STOCK_ROWS = 200
MIN_HOURS_FOR_DEMAND = 24  # fewer recorded hours than this is not enough to estimate a daily demand
DEMAND_SPIKE_RATIO = 1.5  # last 24 h at least 1.5x busier than before = "demand spike" flag
MAX_POSITIONS_PER_COMPARISON = 60


class ToolInputError(Exception):
    """A mistake the caller can fix. The message is shown to them as it is."""


# =============================================================================================================
# Small helpers
# =============================================================================================================
def safe_tool(function):
    """Turn expected errors into {"ok": False, "error": ...} and hide unexpected ones."""

    @wraps(function)
    def wrapper(user, *args, **kwargs):
        try:
            if user is None or not getattr(user, "is_authenticated", False) or not user.is_active:
                raise ToolInputError("Authentication required: the tool must run as an active user.")
            return function(user, *args, **kwargs)
        except (ToolInputError, InvalidInputError, InsufficientDataError) as error:
            return {"ok": False, "error": str(error)}
        except Exception:  # noqa: BLE001 - we log details but never show internals to the caller
            logger.exception("Unexpected error in tool %s", function.__name__)
            return {"ok": False, "error": "Internal error. The incident was logged; please contact the maintainers."}

    return wrapper


def _whole_number(value, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ToolInputError(f"{name} must be a whole number between {low} and {high}.")
    return value


def _text(value, name: str, max_length: int = 80) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.strip()) > max_length:
        raise ToolInputError(f"{name} must be text of at most {max_length} characters.")
    return value.strip()


def _governorate(value) -> str:
    text = _text(value, "governorate")
    if text and text not in GOVERNORATES:
        raise ToolInputError("Unknown governorate. Use one of: " + ", ".join(GOVERNORATES))
    return text


def _node_code(value) -> str:
    text = _text(value, "node_code", 48)
    if not NODE_CODE_RE.match(text):
        raise ToolInputError("node_code looks invalid (example: KAS-PHA-01-A10BA02).")
    return text


def _visible_positions(user):
    """All medication positions this user is allowed to see."""
    queryset = MedicationInventory.objects.select_related("facility", "medication")
    return scoped(queryset, user, "facility")


def _find_position(user, node_code: str) -> MedicationInventory:
    position = _visible_positions(user).filter(node_code=node_code).first()
    if position is None:
        # Same message for "does not exist" and "not yours": we do not reveal what exists elsewhere.
        raise ToolInputError("No medication position with that node_code is visible to your account.")
    return position


ATC_CODE_RE = re.compile(r"^[A-Za-z][0-9]{2}[A-Za-z]{2}[0-9]{2}$")  # e.g. A10BA02


def _filter_by_medication(queryset, medication: str):
    """``medication`` is an ATC code (e.g. A10BA02) or part of the medication name (e.g. metformin)."""
    if ATC_CODE_RE.match(medication):
        return queryset.filter(medication__atc_code=medication.upper())
    return queryset.filter(medication__dci_name__icontains=medication)


def _data_origin(position: MedicationInventory) -> str:
    return "SIMULATED" if position.is_simulated else "OBSERVED"


def _position_summary(position: MedicationInventory) -> dict:
    return {
        "node_code": position.node_code,
        "facility_code": position.facility.code,
        "facility_name": position.facility.name,
        "governorate": position.facility.governorate,
        "medication": str(position.medication),
        "atc_code": position.medication.atc_code,
        "data_origin": _data_origin(position),
    }


# =============================================================================================================
# Tool 1: get_medication_stock
# =============================================================================================================
@safe_tool
def get_medication_stock(
    user, node_code: str = "", facility_code: str = "", medication: str = "", governorate: str = "", limit: int = 50
) -> dict:
    """List current stock of the medication positions the caller may see (observed values from telemetry)."""
    node_code = _text(node_code, "node_code", 48)
    facility_code = _text(facility_code, "facility_code", 32)
    medication = _text(medication, "medication")
    governorate = _governorate(governorate)
    limit = _whole_number(limit, "limit", 1, MAX_STOCK_ROWS)

    positions = _visible_positions(user)
    if node_code:
        positions = positions.filter(node_code=node_code)
    if facility_code:
        positions = positions.filter(facility__code=facility_code)
    if medication:
        positions = _filter_by_medication(positions, medication)
    if governorate:
        positions = positions.filter(facility__governorate=governorate)

    rows = list(positions.order_by("node_code")[: limit + 1])
    truncated = len(rows) > limit
    result = []
    for position in rows[:limit]:
        item = _position_summary(position)
        item.update({
            "current_stock_units": position.current_stock_units,
            "reorder_threshold_units": position.reorder_threshold_units,
            "below_reorder_threshold": position.current_stock_units < position.reorder_threshold_units,
            "stock_as_of": position.last_reading_at.isoformat() if position.last_reading_at else None,
            "redistribution_hold": position.is_redistribution_hold,
        })
        result.append(item)
    return {"ok": True, "count": len(result), "truncated": truncated, "positions": result}


# =============================================================================================================
# Tool 2: analyze_medication_anomaly
# =============================================================================================================
@safe_tool
def analyze_medication_anomaly(user, node_code: str, lookback_hours: int = 168, contamination: float = 0.02) -> dict:
    """Find unusual hours (consumption, dispensing, unexplained stock loss) in one position's recent history."""
    node_code = _node_code(node_code)
    lookback_hours = _whole_number(lookback_hours, "lookback_hours", 24, 24 * 30)
    settings = DetectorSettings(contamination=contamination)
    settings.validate()  # reject a bad contamination value before touching the database
    position = _find_position(user, node_code)

    records, skipped = load_hourly_records(position, lookback_hours)
    base = {"ok": True, **_position_summary(position), "lookback_hours": lookback_hours,
            "clean_hourly_records": len(records), "skipped_rows": skipped, "disclaimer": DISCLAIMER}

    if len(records) < settings.min_training_rows:
        base.update(
            status="INSUFFICIENT_DATA", anomalies=[],
            message=f"Only {len(records)} clean hourly records; at least {settings.min_training_rows} are needed.",
        )
        return base

    # The model learns "normal" from this position's own recent history and then flags the odd hours.
    detector = MedicationAnomalyDetector(settings).fit(records)
    results = detector.score(records)
    unusual = sorted((r for r in results if r.is_unusual), key=lambda r: r.anomaly_score, reverse=True)
    base.update(
        status="OK",
        method="IsolationForest on the position's own history (self-referenced)",
        unusual_hours=len(unusual),
        anomalies=[r.to_dict() for r in unusual[:10]],
    )
    return base


# =============================================================================================================
# Tool 3: forecast_medication_shortage
# =============================================================================================================
@safe_tool
def forecast_medication_shortage(user, node_code: str, horizon_days: int = 14, window_hours: int = 168) -> dict:
    """
    Estimate demand and days until the stock runs out for one position.

    The default window is 168 hours (7 days) so that a demand trend can be used when 5 full days of data
    exist. With less data the forecast says it assumes flat demand.
    """
    node_code = _node_code(node_code)
    settings = ForecastSettings(
        horizon_days=_whole_number(horizon_days, "horizon_days", 1, 90),
        window_hours=_whole_number(window_hours, "window_hours", 24, 24 * 30),
    )
    position = _find_position(user, node_code)

    records, skipped = load_hourly_records(position, settings.window_hours)
    result = forecast_shortage(
        demand_history(records), position.current_stock_units, position.last_reading_at, settings
    )
    return {"ok": True, **_position_summary(position), "skipped_rows": skipped, **result.to_dict()}


# =============================================================================================================
# Shared by tools 4 and 5: stock + demand for every visible position of one medication
# =============================================================================================================
def _collect_positions(user, medication: str, governorate: str, window_hours: int) -> List[dict]:
    if not medication:
        raise ToolInputError("medication is required (ATC code such as A10BA02, or a name such as metformin).")
    positions = _filter_by_medication(_visible_positions(user), medication)
    if governorate:
        positions = positions.filter(facility__governorate=governorate)
    positions = list(positions.order_by("node_code")[: MAX_POSITIONS_PER_COMPARISON])
    if not positions:
        raise ToolInputError("No visible positions found for that medication (and governorate).")

    collected = []
    for position in positions:
        records, _ = load_hourly_records(position, window_hours)
        history = demand_history(records)
        daily = estimate_daily_demand(history, window_hours) if len(history) >= MIN_HOURS_FOR_DEMAND else None
        item = _position_summary(position)
        item.update({
            "position": position,
            "stock": position.current_stock_units,
            "daily_demand": daily,
            "days_of_cover": (position.current_stock_units / daily) if daily else None,
            "demand_change_ratio": demand_change_ratio(history, window_hours),
        })
        collected.append(item)
    return collected


def _public_view(item: dict) -> dict:
    """Remove the internal model object and round numbers for the answer."""
    ratio = item["demand_change_ratio"]
    return {
        "node_code": item["node_code"],
        "facility_code": item["facility_code"],
        "facility_name": item["facility_name"],
        "governorate": item["governorate"],
        "current_stock_units": round(item["stock"], 1),
        "daily_demand_estimate": None if item["daily_demand"] is None else round(item["daily_demand"], 1),
        "days_of_cover": None if item["days_of_cover"] is None else round(item["days_of_cover"], 1),
        "demand_change_ratio": ratio,
        "demand_spike": ratio is not None and ratio >= DEMAND_SPIKE_RATIO,
        "data_origin": item["data_origin"],
    }


# =============================================================================================================
# Tool 4: compare_regional_inventory
# =============================================================================================================
@safe_tool
def compare_regional_inventory(user, medication: str, governorate: str = "", window_hours: int = 72) -> dict:
    """Compare stock, demand and days of cover of one medication between facilities and governorates."""
    medication = _text(medication, "medication")
    governorate = _governorate(governorate)
    window_hours = _whole_number(window_hours, "window_hours", 24, 24 * 30)
    items = _collect_positions(user, medication, governorate, window_hours)

    by_governorate = {}
    for item in items:
        group = by_governorate.setdefault(item["governorate"], {"stock": 0.0, "demand": 0.0, "compared": 0, "low": 0, "spikes": 0})
        group["stock"] += item["stock"]
        if item["daily_demand"] is not None:
            group["demand"] += item["daily_demand"]
            group["compared"] += 1
            if item["days_of_cover"] is not None and item["days_of_cover"] < 7:
                group["low"] += 1
        if item["demand_change_ratio"] is not None and item["demand_change_ratio"] >= DEMAND_SPIKE_RATIO:
            group["spikes"] += 1

    summaries = []
    for name, group in sorted(by_governorate.items()):
        summaries.append({
            "governorate": name,
            "total_stock_units": round(group["stock"], 1),
            "total_daily_demand": round(group["demand"], 1),
            "days_of_cover": round(group["stock"] / group["demand"], 1) if group["demand"] > 0 else None,
            "positions_with_demand_data": group["compared"],
            "positions_below_7_days_cover": group["low"],
            "positions_with_demand_spike": group["spikes"],
        })
    return {
        "ok": True,
        "medication": items[0]["medication"],
        "window_hours": window_hours,
        "positions": [_public_view(item) for item in items],
        "governorates": summaries,
        "notes": [
            "days_of_cover = current stock / estimated daily demand (observed telemetry, no forecast trend).",
            f"demand_spike means the last 24 hours were at least {DEMAND_SPIKE_RATIO}x busier than the hours before.",
            "Only positions visible to your account are compared.",
        ],
    }


# =============================================================================================================
# Tool 5: recommend_stock_redistribution
# =============================================================================================================
@safe_tool
def recommend_stock_redistribution(
    user, medication: str, governorate: str = "", low_cover_days: int = 7, target_cover_days: int = 14,
    window_hours: int = 72,
) -> dict:
    """Suggest transfers from facilities with surplus to facilities running low. Recommendation only."""
    medication = _text(medication, "medication")
    governorate = _governorate(governorate)
    low_cover_days = _whole_number(low_cover_days, "low_cover_days", 1, 60)
    target_cover_days = _whole_number(target_cover_days, "target_cover_days", 2, 90)
    window_hours = _whole_number(window_hours, "window_hours", 24, 24 * 30)
    if low_cover_days >= target_cover_days:
        raise ToolInputError("low_cover_days must be smaller than target_cover_days.")

    items = _collect_positions(user, medication, governorate, window_hours)

    receivers, donors, excluded = [], [], []
    for item in items:
        if item["daily_demand"] is None or item["daily_demand"] <= 0:
            excluded.append({"node_code": item["node_code"], "reason": "No usable demand data (cannot judge cover)."})
        elif item["position"].is_redistribution_hold:
            excluded.append({"node_code": item["node_code"], "reason": "Position is on redistribution hold."})
        elif item["days_of_cover"] < low_cover_days:
            # Receiver: needs enough units to reach the target cover.
            item["need"] = item["daily_demand"] * target_cover_days - item["stock"]
            receivers.append(item)
        else:
            # Donor: may give away what exceeds the target cover (it keeps target_cover_days for itself).
            surplus = item["stock"] - item["daily_demand"] * target_cover_days
            if surplus >= 1:
                item["surplus"] = surplus
                donors.append(item)

    receivers.sort(key=lambda i: i["days_of_cover"])  # most urgent first
    recommendations, unmet = [], []
    for receiver in receivers:
        need_left = receiver["need"]
        # Prefer donors in the same governorate, then the biggest surplus.
        donors.sort(key=lambda d: (d["governorate"] != receiver["governorate"], -d["surplus"]))
        for donor in donors:
            units = int(min(need_left, donor["surplus"]))
            if units < 1:
                continue
            recommendations.append({
                "from_facility": donor["facility_code"],
                "to_facility": receiver["facility_code"],
                "units": units,
                "same_governorate": donor["governorate"] == receiver["governorate"],
                "reason": (
                    f"{receiver['facility_code']} has {receiver['days_of_cover']:.1f} days of cover (below {low_cover_days}); "
                    f"{donor['facility_code']} would still keep {target_cover_days} days after sending {units} units."
                ),
            })
            donor["surplus"] -= units
            need_left -= units
            if need_left < 1:
                break
        if need_left >= 1:
            unmet.append({"facility_code": receiver["facility_code"], "units_still_needed": int(need_left)})

    return {
        "ok": True,
        "medication": items[0]["medication"],
        "recommendations": recommendations,
        "unmet_needs": unmet,
        "positions_at_risk": [_public_view(r) for r in receivers],
        "positions_excluded": excluded,
        "note": (
            "RECOMMENDATION ONLY. Nothing was created or changed. A human must approve any transfer "
            "through the redistribution request workflow. Only positions visible to your account were considered."
        ),
    }
