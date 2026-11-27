import os

from asgiref.sync import sync_to_async

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:
    class FastMCP:
        '''Lightweight fallback decorator shim when running outside the Docker/MCP venv.'''
        def __init__(self, name: str):
            self.name = name
        def resource(self, uri: str):
            def decorator(fn):
                return fn
            return decorator
        def tool(self, *args, **kwargs):
            def decorator(fn):
                return fn
            return decorator
        def prompt(self):
            def decorator(fn):
                return fn
            return decorator
        def run(self, *args, **kwargs):
            # Never pretend to serve: without the real library nothing can connect to this server.
            raise RuntimeError(
                "The 'mcp' package (version 1.x, which provides mcp.server.fastmcp) is not installed. "
                "Run: pip install -r requirements/week2.txt"
            )

mcp = FastMCP("TuniSovereign-MCP-Server")

GOVERNORATE_POLICIES = {
    "Kasserine": {"max_daily_quota": 4200.0, "critical_threshold": 35.0, "priority_tier": "Priority-A (Interior Aquifer)"},
    "Sidi_Bouzid": {"max_daily_quota": 4500.0, "critical_threshold": 33.0, "priority_tier": "Priority-A (Agricultural Basin)"},
    "Gafsa": {"max_daily_quota": 3800.0, "critical_threshold": 36.0, "priority_tier": "Priority-A (Mining & Oasis Basin)"},
    "Kairouan": {"max_daily_quota": 4400.0, "critical_threshold": 34.0, "priority_tier": "Priority-A (Central Plain)"},
    "Tozeur": {"max_daily_quota": 4000.0, "critical_threshold": 35.0, "priority_tier": "Priority-A (Southern Oasis / Solar)"},
    "Tunis": {"max_daily_quota": 5000.0, "critical_threshold": 30.0, "priority_tier": "Standard-Urban"},
}


# LEGACY (starter template, Track 01 water demo). These two functions are kept so that agent/langgraph_agent.py
# (Week 3) can still import them, but they are NOT registered as MCP resources/tools any more: they are
# water-specific, use illustrative numbers and would mislead an agent working on medication stock.
def get_governorate_quota_policy(governorate: str) -> dict:
    '''LEGACY water-quota demo policy (illustrative numbers, not official).'''
    return GOVERNORATE_POLICIES.get(
        governorate,
        {"max_daily_quota": 4000.0, "critical_threshold": 35.0, "priority_tier": "Standard"},
    )


def calculate_sovereign_quota_allocation(
    governorate: str,
    current_metric_value: float,
    ambient_temp_c: float = 31.0,
    requested_units: float = 1200.0,
) -> dict:
    '''LEGACY water-quota demo calculation (starter template). Not registered as an MCP tool.'''
    policy = get_governorate_quota_policy(governorate)
    max_quota = policy["max_daily_quota"]
    critical_threshold = policy["critical_threshold"]

    stress_factor = 1.0 + max(0.0, (critical_threshold - current_metric_value) / 100.0) + max(0.0, (ambient_temp_c - 28.0) / 100.0)
    recommended_units = round(min(max_quota, requested_units * stress_factor), 2)
    within_quota = recommended_units <= max_quota

    return {
        "governorate": governorate,
        "priority_tier": policy["priority_tier"],
        "recommended_units": recommended_units,
        "max_daily_quota": max_quota,
        "within_quota": within_quota,
        "utilization_ratio": round(recommended_units / max(1.0, max_quota), 4),
    }


@mcp.prompt()
def sovereign_auditor_system_prompt(track_name: str, governorate: str) -> str:
    '''Standardized system prompt template for the TuniSovereign LangGraph agent.'''
    return (
        f"You are the autonomous TuniSovereign-AI auditor for {track_name} in {governorate}, Tunisia. "
        "Always verify telemetry anomalies via ML, check governorate quotas via MCP tools, and anchor "
        "privacy-preserving ZK commitments before authorizing physical actuation or fund release."
    )


# =============================================================================================================
# Track 5 - Tunihara-MedGuard tools (Week 2)
#
# The real logic lives in mcp_server/medguard_tools.py (plain functions). The functions below only
#   1) find out WHO is calling (a JWT access token), so the Week 1 role and facility scoping applies, and
#   2) run the plain function in a worker thread (Django's database layer cannot run inside the async loop).
#
# Who is calling?  The MCP server acts as ONE account. Create a short-lived token for it with
#       python manage.py mcp_token --username agent_service --minutes 60      (at most 240 minutes)
# and start the server with it in the environment variable MEDGUARD_MCP_TOKEN. Tokens expire, and every
# call checks the token again, so an expired token is refused. No token = every tool answers "not authenticated".
#
# SECURITY RULE: STDIO IS THE ONLY INTENDED TRANSPORT.
# Over stdio the server is started by ONE trusted program (for example the agent) on the same machine.
# Because the whole server runs as ONE account, EVERY client that can reach it acts as that account.
# Therefore do NOT start it with the HTTP/SSE transports and do NOT expose it on a network port unless you
# first add request-level authentication (a token checked on every single request, per client).
# =============================================================================================================
TOKEN_ENV_NAME = "MEDGUARD_MCP_TOKEN"
NOT_AUTHENTICATED = {
    "ok": False,
    "error": f"Not authenticated: set {TOKEN_ENV_NAME} to a valid access token (see manage.py mcp_token).",
}


def _setup_django() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django

    django.setup()  # safe to call more than once


def user_from_token(token: str):
    """Return the active user that owns a valid, unexpired access token, otherwise None."""
    _setup_django()
    from django.contrib.auth import get_user_model
    from rest_framework_simplejwt.exceptions import TokenError
    from rest_framework_simplejwt.tokens import AccessToken

    if not token:
        return None
    try:
        user_id = AccessToken(token)["user_id"]
    except (TokenError, KeyError):
        return None
    return get_user_model().objects.filter(pk=user_id, is_active=True).first()


def _run_as_current_user(tool_name: str, **arguments) -> dict:
    """Runs in a worker thread: identify the caller, call the plain tool function, close DB connections."""
    _setup_django()
    from django.db import connections

    try:
        user = user_from_token(os.environ.get(TOKEN_ENV_NAME, ""))
        if user is None:
            return dict(NOT_AUTHENTICATED)
        from mcp_server import medguard_tools

        return getattr(medguard_tools, tool_name)(user, **arguments)
    finally:
        connections.close_all()


async def _call_tool(tool_name: str, **arguments) -> dict:
    return await sync_to_async(_run_as_current_user)(tool_name, **arguments)


@mcp.tool(description=(
    "List current stock of medication positions you may see (observed values from telemetry, flagged SIMULATED "
    "when synthetic). Optional filters: node_code, facility_code, medication (ATC code or name), governorate."
))
async def get_medication_stock(
    node_code: str = "", facility_code: str = "", medication: str = "", governorate: str = "", limit: int = 50
) -> dict:
    return await _call_tool(
        "get_medication_stock", node_code=node_code, facility_code=facility_code,
        medication=medication, governorate=governorate, limit=limit,
    )


@mcp.tool(description=(
    "Find unusual hours (consumption, dispensing, unexplained stock loss) in one position's recent history with "
    "IsolationForest. Returns anomaly scores and plain-English explanations. A result is a warning for human "
    "review, never proof of fraud."
))
async def analyze_medication_anomaly(node_code: str, lookback_hours: int = 168, contamination: float = 0.02) -> dict:
    return await _call_tool(
        "analyze_medication_anomaly", node_code=node_code, lookback_hours=lookback_hours, contamination=contamination
    )


@mcp.tool(description=(
    "Estimate demand and the days until the stock of one position runs out, with a risk level "
    "(CRITICAL <= 3 days, HIGH <= 7, MEDIUM <= horizon, LOW). Observed data and forecast values are kept apart."
))
async def forecast_medication_shortage(node_code: str, horizon_days: int = 14, window_hours: int = 168) -> dict:
    return await _call_tool(
        "forecast_medication_shortage", node_code=node_code, horizon_days=horizon_days, window_hours=window_hours
    )


@mcp.tool(description=(
    "Compare stock, estimated daily demand and days of cover of one medication (ATC code or name) between the "
    "facilities and governorates you may see, and flag demand spikes."
))
async def compare_regional_inventory(medication: str, governorate: str = "", window_hours: int = 72) -> dict:
    return await _call_tool(
        "compare_regional_inventory", medication=medication, governorate=governorate, window_hours=window_hours
    )


@mcp.tool(description=(
    "Suggest transfers of one medication from facilities with surplus stock to facilities with low days of cover. "
    "RECOMMENDATION ONLY: nothing is created or changed; a human must approve any transfer."
))
async def recommend_stock_redistribution(
    medication: str, governorate: str = "", low_cover_days: int = 7, target_cover_days: int = 14, window_hours: int = 72
) -> dict:
    return await _call_tool(
        "recommend_stock_redistribution", medication=medication, governorate=governorate,
        low_cover_days=low_cover_days, target_cover_days=target_cover_days, window_hours=window_hours,
    )


if __name__ == "__main__":
    # Load Django and the ML code NOW, not during the first tool call. Importing numpy/scikit-learn can take
    # many seconds on a slow disk, and a missing package should stop the server at start-up, not mid-conversation.
    _setup_django()
    from mcp_server import medguard_tools  # noqa: F401

    mcp.run(transport="stdio")  # the only supported mode: see the SECURITY RULE above
