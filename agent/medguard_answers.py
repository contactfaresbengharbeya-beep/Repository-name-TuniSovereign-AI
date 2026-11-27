"""
Week 3 agent - step 4: turn a tool result into a clear answer.

RULE: every number or fact in an answer is copied from the tool result. These functions never calculate a new
stock value, forecast or rule, and they never add medical or CNAM advice that the tools did not return.
"""


def _origin(item: dict) -> str:
    """Synthetic data is always labelled as such."""
    origin = item.get("data_origin")
    return f" [{origin}]" if origin else ""


def _units(value) -> str:
    return "unknown" if value is None else f"{value:g}"


# =============================================================================================================
# One function per kind of result
# =============================================================================================================
def explain_stock(result: dict) -> str:
    positions = result["positions"]
    if not positions:
        return "I found no medication position that matches your request inside your access scope."
    lines = [f"Current stock ({result['count']} position(s) you may see):"]
    for item in positions:
        warning = "  <-- below the reorder threshold" if item["below_reorder_threshold"] else ""
        lines.append(
            f"- {item['node_code']} ({item['facility_name']}, {item['governorate']}): "
            f"{_units(item['current_stock_units'])} units, reorder threshold {_units(item['reorder_threshold_units'])}"
            f"{warning}{_origin(item)}"
        )
    if result["truncated"]:
        lines.append("The list was cut: ask with a facility, medication or governorate to narrow it.")
    return "\n".join(lines)


def explain_forecast(result: dict) -> str:
    stock = result["stock"]
    forecast = result["forecast"]
    lines = [
        f"Shortage forecast for {stock['node_code']} ({stock['facility_name']}){_origin(stock)}:",
        f"- Risk level: {result['risk_level']}",
        f"- Recommended action: {result['recommended_action']}",
    ]
    if forecast["status"] != "OK":
        lines.append("- The forecast status is " + forecast["status"] + ": there is not enough clean data to estimate days left.")
    for sentence in forecast["explanation"]:
        lines.append(f"- {sentence}")
    lines.append("Assumption: " + forecast["assumptions"][0])
    lines.append("This is an estimate for a human planner, not an observation.")
    return "\n".join(lines)


def explain_anomaly(result: dict) -> str:
    if result["status"] != "OK":
        return f"Anomaly check not possible: {result.get('message', result['status'])}\n{result['disclaimer']}"
    anomalies = result["anomalies"]
    if not anomalies:
        return "No unusual hours were found in the analysed period.\n" + result["disclaimer"]
    lines = [f"{result['unusual_hours']} unusual hour(s) found. The strongest ones:"]
    for item in anomalies[:3]:
        lines.append(f"- {item['timestamp']}  score {item['anomaly_score']}  ({item['kind_hint']}): {item['explanation']}")
    lines.append(result["guidance"])
    lines.append("A human should review these hours. " + result["disclaimer"])
    return "\n".join(lines)


def explain_compare(result: dict) -> str:
    lines = [f"Regional comparison for {result['medication']} (window {result['window_hours']} h):"]
    for group in result["governorates"]:
        cover = "unknown" if group["days_of_cover"] is None else f"{group['days_of_cover']:g} days"
        lines.append(
            f"- {group['governorate']}: stock {group['total_stock_units']:g} units, "
            f"daily demand {group['total_daily_demand']:g}, days of cover {cover}, "
            f"{group['positions_below_7_days_cover']} position(s) below 7 days, "
            f"{group['positions_with_demand_spike']} with a demand spike"
        )
    lines.extend(result["notes"])
    return "\n".join(lines)


def explain_redistribution(result: dict, can_record: bool) -> str:
    recommendations = result["recommendations"]
    lines = [f"Redistribution recommendation for {result['medication']}:"]
    if not recommendations:
        lines.append("- No transfer is recommended with the data available.")
    for number, item in enumerate(recommendations, start=1):
        lines.append(f"{number}. Send {item['units']} units from {item['from_facility']} to {item['to_facility']}. {item['reason']}")
    for need in result["unmet_needs"]:
        lines.append(f"- {need['facility_code']} still needs {need['units_still_needed']} units that no donor can cover.")
    for excluded in result["positions_excluded"]:
        lines.append(f"- Not considered: {excluded['node_code']} ({excluded['reason']})")
    lines.append(result["note"])
    if recommendations and can_record:
        lines.append("To keep an audit fingerprint on the blockchain, ask: \"record recommendation 1\" (or \"record all\").")
    return "\n".join(lines)


def explain_recorded(entries: list) -> str:
    lines = ["Recorded on the audit blockchain (confirmed by the transaction receipt and a read-back of the hash):"]
    for entry in entries:
        lines.append(
            f"- {entry['reference']}: block {entry['block_number']}, transaction {entry['tx_hash']}, "
            f"network {entry['network_name']}"
        )
    lines.append("Only a fingerprint (hash) is on the chain. The full record stays in PostgreSQL.")
    return "\n".join(lines)


def explain_verification(result: dict) -> str:
    operation = result["operation"]
    summary = (
        f"{result['reference']}: {operation['units']} units of {operation['medication']} "
        f"from {operation['from_facility']} to {operation['to_facility']}"
    )
    if result["verified"]:
        return f"VERIFIED - {summary}. The database record still matches the hash stored on the blockchain."
    problems = []
    if not result["database_hash_matches"]:
        problems.append("the database record no longer matches its own stored hash")
    if not result["on_chain_recorded"]:
        problems.append("the blockchain has no entry for this reference")
    elif not result["on_chain_matches"]:
        problems.append("the data in the database differs from what was recorded on the blockchain")
    return f"NOT VERIFIED - {summary}. Problem: " + "; ".join(problems) + "."


# =============================================================================================================
# Messages that need no tool result
# =============================================================================================================
HELP_TEXT = (
    "I can help with medication stock and shortages. For example:\n"
    "- \"What is the stock of metformin in Kasserine?\"\n"
    "- \"Forecast the shortage for KAS-PHA-01-A10BA02 over 14 days\"\n"
    "- \"Are there anomalies for KAS-PHA-01-A10BA02?\"\n"
    "- \"Compare metformin between regions\"\n"
    "- \"Recommend a redistribution for metformin\""
)

CNAM_REFUSAL = (
    "I cannot answer questions about CNAM eligibility or reimbursement: this project holds no official CNAM rules "
    "or data, and I will not invent any. Please ask the CNAM or follow the official procedure."
)
