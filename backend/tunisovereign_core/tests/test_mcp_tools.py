"""
Tests for the five MCP tools: input validation, scoping by role, missing data and the FastMCP registration.
The tools are tested twice: as plain functions (most tests) and through the real FastMCP server (last section).
"""
import asyncio
import inspect
import io
import json
from datetime import timedelta

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from backend.tunisovereign_core.models import Prescription, RedistributionRequest, TelemetryReading
from backend.tunisovereign_core.ml.forecasting import ForecastSettings
from mcp_server import medguard_tools as tools
from mcp_server import tunisovereign_mcp as mcp_module

from .conftest import token_for
from .week2_helpers import add_history

User = get_user_model()


# =============================================================================================================
# get_medication_stock
# =============================================================================================================
def test_stock_is_limited_to_the_callers_scope(world):
    u = world.users
    node_codes = lambda user: {p["node_code"] for p in tools.get_medication_stock(user)["positions"]}  # noqa: E731
    assert node_codes(u.coop_kas) == {"KAS-PHA-01-A10BA02", "KAS-PHA-01-A10AE04"}
    assert node_codes(u.auditor_kas) == {"KAS-PHA-01-A10BA02", "KAS-PHA-01-A10AE04", "KAS-HOP-01-A10BA02"}
    assert len(node_codes(u.admin)) == 4 and len(node_codes(u.agent)) == 4
    assert tools.get_medication_stock(u.coop_nofac)["positions"] == []


def test_stock_filters_and_labels(world):
    result = tools.get_medication_stock(world.users.admin, medication="metformin", governorate="Kasserine")
    assert {p["node_code"] for p in result["positions"]} == {"KAS-PHA-01-A10BA02", "KAS-HOP-01-A10BA02"}
    by_atc = tools.get_medication_stock(world.users.admin, medication="a10ae04")  # ATC codes are case-insensitive
    assert [p["atc_code"] for p in by_atc["positions"]] == ["A10AE04"]
    one = tools.get_medication_stock(world.users.admin, node_code="SFA-HOP-01-A10BA02")["positions"][0]
    assert one["current_stock_units"] == 100.0 and one["below_reorder_threshold"] is False


def test_stock_labels_synthetic_and_observed_data_differently(world):
    # Rows are synthetic by default (is_simulated=True); the label must follow the flag.
    row = tools.get_medication_stock(world.users.admin, node_code="KAS-PHA-01-A10BA02")["positions"][0]
    assert row["data_origin"] == "SIMULATED"
    world.inv.kas1_met.is_simulated = False
    world.inv.kas1_met.save()
    row = tools.get_medication_stock(world.users.admin, node_code="KAS-PHA-01-A10BA02")["positions"][0]
    assert row["data_origin"] == "OBSERVED"


def test_stock_reports_below_threshold_and_truncation(world):
    world.inv.kas1_met.current_stock_units = 10.0
    world.inv.kas1_met.save()
    result = tools.get_medication_stock(world.users.admin, limit=2)
    assert result["count"] == 2 and result["truncated"] is True
    low = tools.get_medication_stock(world.users.admin, node_code="KAS-PHA-01-A10BA02")["positions"][0]
    assert low["below_reorder_threshold"] is True


@pytest.mark.parametrize("bad_arguments", [
    {"governorate": "Atlantis"}, {"limit": 0}, {"limit": 1000}, {"limit": "ten"}, {"medication": "x" * 200}, {"facility_code": 123},
])
def test_stock_rejects_bad_input_with_a_message(world, bad_arguments):
    result = tools.get_medication_stock(world.users.admin, **bad_arguments)
    assert result["ok"] is False and result["error"]


# =============================================================================================================
# analyze_medication_anomaly
# =============================================================================================================
def test_anomaly_tool_finds_a_consumption_spike(world):
    add_history(world.inv.kas1_met, hours=120, units_per_hour=3.0, current_stock=500, spike_at=100, spike_units=60.0)
    result = tools.analyze_medication_anomaly(world.users.coop_kas, "KAS-PHA-01-A10BA02", lookback_hours=168)
    assert result["ok"] and result["status"] == "OK"
    assert result["unusual_hours"] >= 1
    top = result["anomalies"][0]
    assert top["observed"]["dispensed_units"] == 60.0 and top["kind_hint"] == "UNUSUAL_CONSUMPTION"
    assert "not prove fraud" in result["disclaimer"]
    assert result["data_origin"] in ("SIMULATED", "OBSERVED")


def test_anomaly_tool_says_so_when_data_is_insufficient(world):
    add_history(world.inv.kas1_met, hours=10)
    result = tools.analyze_medication_anomaly(world.users.admin, "KAS-PHA-01-A10BA02")
    assert result["ok"] and result["status"] == "INSUFFICIENT_DATA" and result["anomalies"] == []
    assert "at least 48" in result["message"]
    no_data = tools.analyze_medication_anomaly(world.users.admin, "KAS-HOP-01-A10BA02")
    assert no_data["status"] == "INSUFFICIENT_DATA"


def test_anomaly_tool_respects_scope_and_validates_input(world):
    add_history(world.inv.sfa_met, hours=60)
    assert tools.analyze_medication_anomaly(world.users.coop_kas, "SFA-HOP-01-A10BA02")["ok"] is False
    assert tools.analyze_medication_anomaly(world.users.auditor_kas, "SFA-HOP-01-A10BA02")["ok"] is False
    assert tools.analyze_medication_anomaly(world.users.auditor_sfa, "SFA-HOP-01-A10BA02")["ok"] is True
    for bad in ({"node_code": "drop table;--"}, {"node_code": "NO-SUCH-NODE-1"}, {"node_code": "KAS-PHA-01-A10BA02", "lookback_hours": 5},
                {"node_code": "KAS-PHA-01-A10BA02", "contamination": 0.9}, {"node_code": 42}):
        assert tools.analyze_medication_anomaly(world.users.admin, **bad)["ok"] is False


# =============================================================================================================
# forecast_medication_shortage
# =============================================================================================================
def test_forecast_tool_calculates_days_remaining(world):
    add_history(world.inv.kas1_met, hours=72, units_per_hour=5.0, current_stock=1200)
    result = tools.forecast_medication_shortage(world.users.coop_kas, "KAS-PHA-01-A10BA02", horizon_days=14)
    assert result["ok"] and result["status"] == "OK"
    assert result["forecast"]["daily_demand_estimate"] == pytest.approx(120, rel=0.1)
    assert result["forecast"]["days_remaining"] == pytest.approx(10, rel=0.15)
    assert result["risk_level"] == "MEDIUM"
    assert result["observed"]["current_stock"] == 1200.0  # observed and forecast stay separate
    assert result["facility_code"] == "KAS-PHA-01" and result["assumptions"]


def test_forecast_tool_never_invents_numbers_without_history(world):
    result = tools.forecast_medication_shortage(world.users.admin, "KAS-HOP-01-A10BA02")
    assert result["ok"] and result["status"] == "INSUFFICIENT_DATA" and result["risk_level"] == "UNKNOWN"
    assert "days_remaining" not in result["forecast"]


def test_forecast_tool_respects_scope_and_validates_input(world):
    add_history(world.inv.sfa_met, hours=72)
    assert tools.forecast_medication_shortage(world.users.coop_kas, "SFA-HOP-01-A10BA02")["ok"] is False
    for bad in ({"horizon_days": 0}, {"horizon_days": 500}, {"window_hours": 3}, {"horizon_days": "soon"}):
        result = tools.forecast_medication_shortage(world.users.admin, "KAS-PHA-01-A10BA02", **bad)
        assert result["ok"] is False


# =============================================================================================================
# compare_regional_inventory
# =============================================================================================================
def prepare_metformin_scenario(world):
    """Kasserine pharmacy runs low (3 days), Kasserine hospital has plenty (40 days), Sfax is comfortable."""
    add_history(world.inv.kas1_met, hours=72, units_per_hour=5.0, current_stock=360)    # 120/day -> 3 days
    add_history(world.inv.kas2_met, hours=72, units_per_hour=5.0, current_stock=4800)   # 120/day -> 40 days
    add_history(world.inv.sfa_met, hours=72, units_per_hour=5.0, current_stock=1800)    # 120/day -> 15 days


def test_compare_shows_facilities_and_governorate_summary(world):
    prepare_metformin_scenario(world)
    result = tools.compare_regional_inventory(world.users.admin, "A10BA02")
    assert result["ok"] and len(result["positions"]) == 3
    by_facility = {p["facility_code"]: p for p in result["positions"]}
    assert by_facility["KAS-PHA-01"]["days_of_cover"] == pytest.approx(3.0, abs=0.5)
    assert by_facility["KAS-HOP-01"]["days_of_cover"] == pytest.approx(40.0, abs=4)
    kasserine = next(g for g in result["governorates"] if g["governorate"] == "Kasserine")
    assert kasserine["positions_below_7_days_cover"] == 1 and kasserine["total_stock_units"] == 5160.0


def test_compare_respects_scope(world):
    prepare_metformin_scenario(world)
    assert len(tools.compare_regional_inventory(world.users.auditor_kas, "metformin")["positions"]) == 2
    coop = tools.compare_regional_inventory(world.users.coop_kas, "metformin")
    assert [p["facility_code"] for p in coop["positions"]] == ["KAS-PHA-01"]
    assert tools.compare_regional_inventory(world.users.coop_nofac, "metformin")["ok"] is False


def test_compare_flags_a_demand_spike_and_missing_demand_data(world):
    add_history(world.inv.kas1_met, hours=24, units_per_hour=2.0, current_stock=500)
    # 48 quiet hours followed by 24 busy hours on another position
    newest = add_history(world.inv.kas2_met, hours=48, units_per_hour=2.0, current_stock=500)
    rows = [TelemetryReading(inventory=world.inv.kas2_met, timestamp=newest + timedelta(hours=h), metric_type=m, value=v)
            for h in range(1, 25) for m, v in (("DISPENSED_UNITS", 8.0), ("RX_COUNT", 4.0), ("STOCK_LEVEL", 400.0))]
    TelemetryReading.objects.bulk_create(rows)
    world.inv.kas2_met.last_reading_at = newest + timedelta(hours=24)
    world.inv.kas2_met.save()
    result = tools.compare_regional_inventory(world.users.admin, "metformin", governorate="Kasserine")
    by_facility = {p["facility_code"]: p for p in result["positions"]}
    assert by_facility["KAS-HOP-01"]["demand_spike"] is True
    assert by_facility["KAS-PHA-01"]["demand_spike"] is False
    # SFA has no telemetry in this test but is outside the governorate filter; check a no-data position separately
    no_data = tools.compare_regional_inventory(world.users.admin, "metformin", governorate="Sfax")["positions"][0]
    assert no_data["daily_demand_estimate"] is None and no_data["days_of_cover"] is None


@pytest.mark.parametrize("bad_arguments", [
    {"medication": ""}, {"medication": "no-such-medicine"}, {"medication": "metformin", "governorate": "Atlantis"},
    {"medication": "metformin", "window_hours": 2}, {"medication": 5},
])
def test_compare_rejects_bad_input(world, bad_arguments):
    assert tools.compare_regional_inventory(world.users.admin, **bad_arguments)["ok"] is False


# =============================================================================================================
# recommend_stock_redistribution
# =============================================================================================================
def test_recommendation_moves_surplus_to_the_facility_running_low(world):
    prepare_metformin_scenario(world)
    result = tools.recommend_stock_redistribution(world.users.admin, "A10BA02")
    assert result["ok"]
    first = result["recommendations"][0]
    assert first["from_facility"] == "KAS-HOP-01" and first["to_facility"] == "KAS-PHA-01"
    assert first["same_governorate"] is True
    # The pharmacy needs 14 days x 120 - 360 = 1320 units; the hospital keeps 14 days (1680) of its 4800.
    assert first["units"] == pytest.approx(1320, abs=130)
    assert result["unmet_needs"] == []
    assert "RECOMMENDATION ONLY" in result["note"]


def test_recommendation_changes_nothing_in_the_database(world):
    prepare_metformin_scenario(world)
    before = {p.pk: p.current_stock_units for p in type(world.inv.kas1_met).objects.all()}
    tools.recommend_stock_redistribution(world.users.admin, "A10BA02")
    assert RedistributionRequest.objects.count() == 0
    assert {p.pk: p.current_stock_units for p in type(world.inv.kas1_met).objects.all()} == before


def test_recommendation_respects_scope(world):
    prepare_metformin_scenario(world)
    coop = tools.recommend_stock_redistribution(world.users.coop_kas, "A10BA02")
    # The pharmacy sees only itself, so it can be a receiver but there is no donor it is allowed to see.
    assert coop["ok"] and coop["recommendations"] == []
    assert coop["unmet_needs"] and coop["unmet_needs"][0]["facility_code"] == "KAS-PHA-01"
    auditor_sfa = tools.recommend_stock_redistribution(world.users.auditor_sfa, "A10BA02")
    assert auditor_sfa["recommendations"] == [] and auditor_sfa["unmet_needs"] == []


def test_positions_on_hold_or_without_data_are_excluded_with_a_reason(world):
    prepare_metformin_scenario(world)
    world.inv.kas2_met.is_redistribution_hold = True
    world.inv.kas2_met.save()
    result = tools.recommend_stock_redistribution(world.users.admin, "A10BA02", governorate="Kasserine")
    assert result["recommendations"] == []
    assert any("hold" in item["reason"] for item in result["positions_excluded"])
    # The insulin position of the Kasserine pharmacy has no telemetry at all in this scenario, so it cannot be
    # judged and must be excluded with a reason (never guessed).
    insulin = tools.recommend_stock_redistribution(world.users.admin, "A10AE04", governorate="Kasserine")
    assert insulin["recommendations"] == []
    assert "No usable demand data" in insulin["positions_excluded"][0]["reason"]


@pytest.mark.parametrize("bad_arguments", [
    {"low_cover_days": 14, "target_cover_days": 14}, {"low_cover_days": 0}, {"target_cover_days": 500},
    {"medication": ""}, {"medication": "metformin", "governorate": "Atlantis"},
])
def test_recommendation_rejects_bad_input(world, bad_arguments):
    arguments = {"medication": "metformin", **bad_arguments}
    assert tools.recommend_stock_redistribution(world.users.admin, **arguments)["ok"] is False


# =============================================================================================================
# Safety rules that apply to every tool
# =============================================================================================================
def test_every_tool_refuses_missing_or_inactive_users(world):
    world.users.admin.is_active = False
    calls = [
        lambda u: tools.get_medication_stock(u),
        lambda u: tools.analyze_medication_anomaly(u, "KAS-PHA-01-A10BA02"),
        lambda u: tools.forecast_medication_shortage(u, "KAS-PHA-01-A10BA02"),
        lambda u: tools.compare_regional_inventory(u, "metformin"),
        lambda u: tools.recommend_stock_redistribution(u, "metformin"),
    ]
    for call in calls:
        for user in (None, world.users.admin):
            result = call(user)
            assert result["ok"] is False and "Authentication" in result["error"]


def test_no_patient_information_is_ever_returned(world):
    prepare_metformin_scenario(world)
    Prescription.objects.create(
        facility=world.kas1, medication=world.metformin, issued_at=timezone.now(), patient_pseudonym="ab" * 32, quantity_units=1,
    )
    outputs = [
        tools.get_medication_stock(world.users.admin),
        tools.analyze_medication_anomaly(world.users.admin, "KAS-PHA-01-A10BA02"),
        tools.forecast_medication_shortage(world.users.admin, "KAS-PHA-01-A10BA02"),
        tools.compare_regional_inventory(world.users.admin, "metformin"),
        tools.recommend_stock_redistribution(world.users.admin, "metformin"),
    ]
    text = json.dumps(outputs, default=str).lower()
    assert "ab" * 32 not in text and "pseudonym" not in text and "patient" not in text


def test_unexpected_errors_are_hidden_from_the_caller(world, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("secret database detail")

    monkeypatch.setattr(tools, "_visible_positions", explode)
    result = tools.get_medication_stock(world.users.admin)
    assert result["ok"] is False and "secret database detail" not in result["error"] and "Internal error" in result["error"]


# =============================================================================================================
# The real FastMCP server
# =============================================================================================================
EXPECTED_TOOLS = {
    "get_medication_stock", "analyze_medication_anomaly", "forecast_medication_shortage",
    "compare_regional_inventory", "recommend_stock_redistribution",
}


def test_the_real_fastmcp_library_is_used_and_tools_are_registered():
    assert type(mcp_module.mcp).__module__.startswith("mcp."), "FastMCP is not installed: the fallback shim is active"
    listed = asyncio.run(mcp_module.mcp.list_tools())
    assert {tool.name for tool in listed} == EXPECTED_TOOLS  # the old water tool is no longer exposed
    for tool in listed:
        assert len(tool.description) > 40  # every tool has a clear description
        assert tool.inputSchema["type"] == "object"


def call_through_mcp(name, arguments):
    async def run():
        try:
            result = await mcp_module.mcp.call_tool(name, arguments)
        finally:
            await sync_to_async(connections.close_all)()
        return result

    result = asyncio.run(run())
    # call_tool returns (content, structured_result) in current mcp versions
    structured = result[1] if isinstance(result, tuple) else None
    if structured is not None:
        return structured.get("result", structured)
    return json.loads(result[0].text)


@pytest.mark.django_db(transaction=True)
def test_mcp_calls_run_as_the_token_owner(world, monkeypatch):
    monkeypatch.setenv(mcp_module.TOKEN_ENV_NAME, token_for(world.users.coop_kas))
    own = call_through_mcp("get_medication_stock", {})
    assert {p["facility_code"] for p in own["positions"]} == {"KAS-PHA-01"}  # Week 1 scoping applies through MCP

    monkeypatch.setenv(mcp_module.TOKEN_ENV_NAME, token_for(world.users.admin))
    everything = call_through_mcp("get_medication_stock", {})
    assert len(everything["positions"]) == 4


@pytest.mark.django_db(transaction=True)
def test_mcp_refuses_missing_garbage_and_expired_tokens(world, monkeypatch):
    expired = AccessToken.for_user(world.users.admin)
    expired.set_exp(lifetime=-timedelta(seconds=5))
    for token in ("", "not.a.token", str(expired)):
        monkeypatch.setenv(mcp_module.TOKEN_ENV_NAME, token)
        result = call_through_mcp("get_medication_stock", {})
        assert result["ok"] is False and "Not authenticated" in result["error"]
    world.users.admin.is_active = False
    world.users.admin.save()
    monkeypatch.setenv(mcp_module.TOKEN_ENV_NAME, token_for(world.users.admin))
    assert call_through_mcp("get_medication_stock", {})["ok"] is False


@pytest.mark.django_db(transaction=True)
def test_every_mcp_tool_works_end_to_end(world, monkeypatch):
    prepare_metformin_scenario(world)
    add_history(world.inv.kas1_ins, hours=60, units_per_hour=2.0, current_stock=400)
    monkeypatch.setenv(mcp_module.TOKEN_ENV_NAME, token_for(world.users.agent))
    calls = {
        "get_medication_stock": {"medication": "metformin"},
        "analyze_medication_anomaly": {"node_code": "KAS-PHA-01-A10AE04"},
        "forecast_medication_shortage": {"node_code": "KAS-PHA-01-A10BA02", "horizon_days": 7},
        "compare_regional_inventory": {"medication": "A10BA02"},
        "recommend_stock_redistribution": {"medication": "A10BA02"},
    }
    for name, arguments in calls.items():
        result = call_through_mcp(name, arguments)
        assert result["ok"] is True, f"{name}: {result}"


@pytest.mark.django_db(transaction=True)
def test_mcp_rejects_wrong_argument_types_before_running(world, monkeypatch):
    monkeypatch.setenv(mcp_module.TOKEN_ENV_NAME, token_for(world.users.admin))
    with pytest.raises(Exception):
        call_through_mcp("forecast_medication_shortage", {"node_code": "KAS-PHA-01-A10BA02", "horizon_days": "many"})
    with pytest.raises(Exception):
        call_through_mcp("analyze_medication_anomaly", {})  # required argument missing


# =============================================================================================================
# manage.py mcp_token
# =============================================================================================================
def test_mcp_token_command_issues_a_short_lived_token_for_the_right_user(world):
    out, err = io.StringIO(), io.StringIO()
    call_command("mcp_token", username="agent_svc", minutes=30, stdout=out, stderr=err)
    token = AccessToken(out.getvalue().strip())
    assert token["user_id"] == str(world.users.agent.pk) and token["role"] == "AGENT_SERVICE"
    lifetime = token["exp"] - token["iat"]
    assert 29 * 60 <= lifetime <= 30 * 60 + 5
    assert out.getvalue().strip() not in err.getvalue()  # the token goes to stdout only, never into messages


@pytest.mark.parametrize("arguments", [
    {"username": "ghost"},
    {"username": "agent_svc", "minutes": 0},
    {"username": "agent_svc", "minutes": 241},   # one minute above the 4-hour cap
    {"username": "agent_svc", "minutes": 9999},
])
def test_mcp_token_command_rejects_bad_input(world, arguments):
    with pytest.raises(CommandError):
        call_command("mcp_token", stdout=io.StringIO(), stderr=io.StringIO(), **arguments)


def test_mcp_token_command_allows_exactly_the_maximum_lifetime(world):
    out = io.StringIO()
    call_command("mcp_token", username="agent_svc", minutes=240, stdout=out, stderr=io.StringIO())
    token = AccessToken(out.getvalue().strip())
    assert token["exp"] - token["iat"] <= 240 * 60 + 5
    assert mcp_module.TOKEN_ENV_NAME == "MEDGUARD_MCP_TOKEN"


def test_the_server_is_started_on_stdio_only():
    """Security rule: the whole server runs as ONE account, so it must never be started on HTTP/SSE here."""
    source = inspect.getsource(mcp_module)
    assert 'mcp.run(transport="stdio")' in source
    assert 'transport="sse"' not in source and 'transport="streamable-http"' not in source
    assert "STDIO IS THE ONLY INTENDED TRANSPORT" in source  # the rule is written down next to the code


def test_forecast_tool_default_window_matches_the_documented_trend_rule():
    expected = ForecastSettings().window_hours  # 168 hours = 7 days
    assert expected >= 24 * ForecastSettings().min_days_for_trend
    assert inspect.signature(tools.forecast_medication_shortage).parameters["window_hours"].default == expected
    assert inspect.signature(mcp_module.forecast_medication_shortage).parameters["window_hours"].default == expected


def test_forecast_tool_uses_a_trend_by_default_when_a_week_of_data_exists(world):
    add_history(world.inv.kas1_met, hours=168, units_per_hour=5.0, current_stock=1200)
    result = tools.forecast_medication_shortage(world.users.admin, "KAS-PHA-01-A10BA02")  # all defaults
    assert result["ok"] and result["forecast"]["trend_used"] is True
    assert any("Trend from" in line for line in result["explanation"])


def test_forecast_tool_says_flat_demand_when_only_three_days_exist(world):
    add_history(world.inv.kas1_met, hours=72, units_per_hour=5.0, current_stock=1200)
    result = tools.forecast_medication_shortage(world.users.admin, "KAS-PHA-01-A10BA02")
    assert result["forecast"]["trend_used"] is False
    assert any("assumed flat" in line for line in result["explanation"])


def test_mcp_token_command_refuses_inactive_users(world):
    world.users.agent.is_active = False
    world.users.agent.save()
    with pytest.raises(CommandError):
        call_command("mcp_token", username="agent_svc", stdout=io.StringIO(), stderr=io.StringIO())
