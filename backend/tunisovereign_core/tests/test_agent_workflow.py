"""
Week 3 tests - the LangGraph agent (agent/medguard_agent.py): the graph, the use of the existing Week 2 tools
and skills, access control, error handling and the "never invent anything" rules.
These tests use the in-memory checkpointer; PostgreSQL checkpointing is tested in test_agent_checkpoint.py.
"""
import pytest

from agent import medguard_agent as agent_module
from agent.medguard_agent import MedGuardAgent
from agent.medguard_request import (
    ANOMALY, CNAM_RULES, COMPARE, FORECAST, RECORD_AUDIT, REDISTRIBUTE, STOCK, UNKNOWN, VERIFY_AUDIT,
    QuestionError, analyze_question,
)
from backend.tunisovereign_core.models import OnChainZKReceipt, RedistributionRequest
from contracts.audit_chain import AuditChain
from mcp_server import medguard_tools
from mcp_server import tunisovereign_mcp as mcp_module

from .week2_helpers import add_history
from .week3_helpers import prepare_metformin_scenario

NAMES = ["Metformin", "Insulin glargine", "Insulin"]
FULL_PATH = ["analyze_request", "select_tool", "execute_tool", "interpret_result", "final_response"]
NO_TOOL_PATH = ["analyze_request", "select_tool", "interpret_result", "final_response"]


@pytest.fixture(scope="module")
def chain():
    return AuditChain.local_test_chain()


def ask(user, question, chain=None, label="default", agent=None):
    return (agent or MedGuardAgent(user, audit_chain=chain)).ask(question, label)


# =============================================================================================================
# Step 1 - understanding the question (pure functions, no database)
# =============================================================================================================
@pytest.mark.parametrize("question, intent", [
    ("What is the stock of metformin in Kasserine?", STOCK),
    ("How many units are available?", STOCK),
    ("Will KAS-PHA-01-A10BA02 run out of stock?", FORECAST),
    ("Give me the shortage forecast for 7 days", FORECAST),
    ("Are there any unusual movements for KAS-PHA-01-A10BA02?", ANOMALY),
    ("Compare metformin between regions", COMPARE),
    ("Recommend a redistribution of metformin", REDISTRIBUTE),
    ("Record recommendation 1 on the blockchain", RECORD_AUDIT),
    ("Verify MGA-1A2B3C4D5E6F", VERIFY_AUDIT),
    ("Is this patient eligible for CNAM reimbursement?", CNAM_RULES),
    ("Tell me a joke", UNKNOWN),
])
def test_the_intent_is_recognised(question, intent):
    assert analyze_question(question, NAMES)["intent"] == intent


def test_codes_are_extracted_exactly():
    found = analyze_question("forecast kas-pha-01-a10ba02 for 21 days in Sidi Bouzid", NAMES)
    assert found["node_code"] == "KAS-PHA-01-A10BA02" and found["horizon_days"] == 21
    assert found["governorate"] == "Sidi_Bouzid" and found["facility_code"] == ""  # a node code is not a facility code
    assert analyze_question("stock at KAS-HOP-01", NAMES)["facility_code"] == "KAS-HOP-01"
    assert analyze_question("redistribute a10ba02", NAMES)["medication"] == "A10BA02"
    assert analyze_question("redistribute insulin glargine", NAMES)["medication"] == "Insulin glargine"  # longest name wins
    assert analyze_question("redistribute something", NAMES)["medication"] == ""  # nothing is guessed


@pytest.mark.parametrize("bad", ["", "   ", None, 42, "x" * 501])
def test_unusable_questions_raise_a_question_error(bad):
    with pytest.raises(QuestionError):
        analyze_question(bad, NAMES)


# =============================================================================================================
# The graph: nodes and transitions
# =============================================================================================================
def test_the_graph_has_the_documented_nodes_and_edges():
    drawn = MedGuardAgent.__new__(MedGuardAgent)
    drawn.nodes = agent_module.MedGuardNodes(user=None)
    graph = agent_module.build_graph(drawn.nodes, None).get_graph()
    assert set(graph.nodes) == {
        "__start__", "analyze_request", "select_tool", "execute_tool", "audit_step", "interpret_result", "final_response", "__end__",
    }
    edges = {(edge.source, edge.target, edge.conditional) for edge in graph.edges}
    assert ("__start__", "analyze_request", False) in edges
    assert ("analyze_request", "select_tool", False) in edges
    # The only decision: after select_tool.
    assert {e for e in edges if e[2]} == {
        ("select_tool", "execute_tool", True), ("select_tool", "audit_step", True), ("select_tool", "interpret_result", True),
    }
    assert ("execute_tool", "interpret_result", False) in edges and ("audit_step", "interpret_result", False) in edges
    assert ("interpret_result", "final_response", False) in edges and ("final_response", "__end__", False) in edges


def test_the_routing_function_makes_the_three_possible_decisions():
    route = agent_module.route_after_selection
    assert route({"error": "x", "tool_name": ""}) == "interpret_result"
    assert route({"error": "", "tool_name": "record_audit"}) == "audit_step"
    assert route({"error": "", "tool_name": "verify_audit"}) == "audit_step"
    assert route({"error": "", "tool_name": "get_medication_stock"}) == "execute_tool"


def test_a_tool_question_runs_every_node_in_order(world):
    reply = ask(world.users.admin, "What is the stock of metformin?")
    assert reply["steps"] == FULL_PATH and reply["intent"] == STOCK and reply["tool"] == "get_medication_stock" and reply["ok"]


def test_a_question_without_a_tool_skips_execution(world):
    reply = ask(world.users.admin, "Tell me a joke")
    assert reply["steps"] == NO_TOOL_PATH and reply["tool"] == ""
    assert reply["ok"] is False and "I can help with medication stock" in reply["answer"]


# =============================================================================================================
# Existing Week 2 tools and skills are reused, not copied
# =============================================================================================================
def test_the_agent_calls_the_same_functions_the_mcp_server_exposes():
    assert set(agent_module.TOOLS) == {"get_medication_stock", "compare_regional_inventory", "recommend_stock_redistribution"}
    for name, function in agent_module.TOOLS.items():
        assert function is getattr(medguard_tools, name)  # the very same function object, no copy
    # ... and the MCP server registers tools with these same names.
    registered = {tool.name for tool in __import__("asyncio").run(mcp_module.mcp.list_tools())}
    assert set(agent_module.TOOLS) <= registered


def test_the_agent_hands_the_user_and_the_extracted_values_to_the_tool(world, monkeypatch):
    calls = []

    def spy(user, **arguments):
        calls.append((user, arguments))
        return {"ok": True, "count": 0, "truncated": False, "positions": []}

    monkeypatch.setitem(agent_module.TOOLS, "get_medication_stock", spy)
    ask(world.users.auditor_kas, "stock of metformin in Kasserine")
    assert len(calls) == 1
    user, arguments = calls[0]
    assert user == world.users.auditor_kas  # the real user object, so the tool applies the scope rules
    assert arguments == {"node_code": "", "facility_code": "", "medication": "Metformin", "governorate": "Kasserine"}


def test_forecast_and_anomaly_questions_use_the_week2_skills(world):
    add_history(world.inv.kas1_met, hours=120, units_per_hour=3.0, current_stock=500, spike_at=100, spike_units=60.0)
    forecast = ask(world.users.admin, "Will KAS-PHA-01-A10BA02 run out in 14 days?")
    assert forecast["tool"] == "ShortageForecastingSkill" and forecast["ok"]
    assert "Risk level:" in forecast["answer"] and "Recommended action:" in forecast["answer"]
    anomaly = ask(world.users.admin, "Any unusual hours for KAS-PHA-01-A10BA02?")
    assert anomaly["tool"] == "AnomalyDetectionSkill" and "unusual hour(s) found" in anomaly["answer"]
    assert "does not prove fraud" in anomaly["answer"] or "not prove fraud" in anomaly["answer"]


# =============================================================================================================
# No invented values
# =============================================================================================================
def test_every_number_in_the_stock_answer_comes_from_the_database(world):
    world.inv.kas1_met.current_stock_units = 123.0
    world.inv.kas1_met.reorder_threshold_units = 200.0
    world.inv.kas1_met.save()
    answer = ask(world.users.coop_kas, "stock of metformin")["answer"]
    assert "KAS-PHA-01-A10BA02" in answer and "123 units" in answer and "reorder threshold 200" in answer
    assert "below the reorder threshold" in answer and "[SIMULATED]" in answer


def test_the_forecast_answer_repeats_the_skill_result_exactly(world):
    add_history(world.inv.kas1_met, hours=72, units_per_hour=5.0, current_stock=360)
    from agent.skills.medguard_skills import ShortageForecastingSkill

    direct = ShortageForecastingSkill().execute(world.users.admin, "KAS-PHA-01-A10BA02", 14)
    answer = ask(world.users.admin, "forecast KAS-PHA-01-A10BA02 over 14 days")["answer"]
    assert f"Risk level: {direct['risk_level']}" in answer
    assert direct["recommended_action"] in answer
    for sentence in direct["forecast"]["explanation"]:
        assert sentence in answer


def test_missing_data_is_reported_as_missing_not_filled_in(world):
    add_history(world.inv.kas1_met, hours=5)  # far too little history
    answer = ask(world.users.admin, "forecast KAS-PHA-01-A10BA02")["answer"]
    assert "INSUFFICIENT_DATA" in answer or "not enough" in answer.lower()


def test_cnam_questions_are_refused_and_no_tool_runs(world, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("no tool may run for a CNAM question")

    for name in agent_module.TOOLS:
        monkeypatch.setitem(agent_module.TOOLS, name, forbidden)
    reply = ask(world.users.admin, "Is the patient eligible for CNAM reimbursement of insulin?")
    assert reply["steps"] == NO_TOOL_PATH and "will not invent any" in reply["answer"]


@pytest.mark.parametrize("question, expected", [
    ("forecast the shortage", "node code"),
    ("any anomaly?", "node code"),
    ("compare regions", "Which medication"),
    ("recommend a redistribution", "Which medication"),
    ("verify the audit entry", "reference"),
])
def test_missing_values_make_the_agent_ask_instead_of_guess(world, chain, question, expected):
    reply = ask(world.users.admin, question, chain)
    assert expected in reply["answer"] and reply["tool"] == "" and reply["ok"] is False


# =============================================================================================================
# Access control (Week 1 roles and facility scoping still apply)
# =============================================================================================================
def test_stock_answers_follow_the_role_and_facility_scope(world):
    positions = lambda user: ask(user, "stock of metformin")["answer"]  # noqa: E731
    pharmacist = positions(world.users.coop_kas)
    assert "KAS-PHA-01-A10BA02" in pharmacist and "KAS-HOP-01" not in pharmacist and "SFA-HOP-01" not in pharmacist
    auditor = positions(world.users.auditor_kas)
    assert "KAS-HOP-01-A10BA02" in auditor and "SFA-HOP-01" not in auditor
    assert "SFA-HOP-01-A10BA02" in positions(world.users.admin)
    assert "no medication position" in positions(world.users.coop_nofac)


def test_a_position_outside_the_scope_looks_like_one_that_does_not_exist(world):
    hidden = ask(world.users.coop_kas, "forecast SFA-HOP-01-A10BA02")["answer"]
    unknown = ask(world.users.coop_kas, "forecast ZZZ-ZZZ-01-A10BA02")["answer"]
    assert hidden == unknown and "No medication position with that node_code is visible" in hidden


def test_an_inactive_or_anonymous_user_gets_nothing(world):
    world.users.admin.is_active = False
    reply = ask(world.users.admin, "stock of metformin")
    assert reply["ok"] is False and "Authentication required" in reply["answer"] and reply["steps"] == []

    class Anonymous:
        is_authenticated = False
        is_active = False
        pk = None

    assert ask(Anonymous(), "stock")["ok"] is False


def test_redistribution_advice_only_uses_what_the_user_may_see(world):
    prepare_metformin_scenario(world)
    pharmacist = ask(world.users.coop_kas, "recommend a redistribution of metformin")["answer"]
    assert "KAS-HOP-01" not in pharmacist.replace("Not considered", "")  # the hospital is invisible to the pharmacist
    assert "no donor" in pharmacist.lower() or "still needs" in pharmacist or "No transfer" in pharmacist


# =============================================================================================================
# Error handling
# =============================================================================================================
def test_a_tool_error_is_passed_on_as_a_message(world, monkeypatch):
    monkeypatch.setitem(agent_module.TOOLS, "compare_regional_inventory", lambda user, **kw: {"ok": False, "error": "window_hours is wrong"})
    reply = ask(world.users.admin, "compare metformin")
    assert reply["ok"] is False and reply["answer"] == "window_hours is wrong"
    assert reply["steps"] == FULL_PATH  # the tool ran, then the error was explained


def test_a_crashing_tool_never_leaks_its_error(world, monkeypatch):
    def crash(user, **kwargs):
        raise RuntimeError("secret internal detail: password=hunter2")

    monkeypatch.setitem(agent_module.TOOLS, "get_medication_stock", crash)
    reply = ask(world.users.admin, "stock of metformin")
    assert reply["ok"] is False and "hunter2" not in reply["answer"] and "failed unexpectedly" in reply["answer"]


def test_a_bad_question_gets_a_friendly_answer(world):
    for bad in ("", "x" * 600, None):
        reply = ask(world.users.admin, bad)
        assert reply["ok"] is False and reply["answer"]


def test_a_bad_conversation_name_is_refused(world):
    for label in ("", "../etc", "a b", "x" * 41, None):
        reply = ask(world.users.admin, "stock", label=label)
        assert reply["ok"] is False and "conversation name" in reply["answer"]


def test_the_agent_never_changes_stock_or_creates_requests(world):
    prepare_metformin_scenario(world)
    before = {p.pk: p.current_stock_units for p in type(world.inv.kas1_met).objects.all()}
    ask(world.users.admin, "recommend a redistribution of metformin")
    assert RedistributionRequest.objects.count() == 0
    assert {p.pk: p.current_stock_units for p in type(world.inv.kas1_met).objects.all()} == before


# =============================================================================================================
# Redistribution -> memory -> blockchain audit (the whole story)
# =============================================================================================================
def test_the_redistribution_answer_is_numbered_and_remembered(world, chain):
    prepare_metformin_scenario(world)
    agent = MedGuardAgent(world.users.admin, audit_chain=chain)
    answer = agent.ask("recommend a redistribution of metformin")["answer"]
    assert "1. Send" in answer and "KAS-HOP-01" in answer and "KAS-PHA-01" in answer and "RECOMMENDATION ONLY" in answer
    assert 'record recommendation 1' in answer  # offered because this user may record and a chain exists
    remembered = agent.graph.get_state({"configurable": {"thread_id": f"medguard:u{world.users.admin.pk}:default"}}).values
    assert remembered["last_recommendations"][0]["from_facility"] == "KAS-HOP-01"
    assert set(remembered["last_recommendations"][0]) == {"medication", "from_facility", "to_facility", "units", "recommended_at"}


def test_a_recommendation_is_recorded_on_the_chain_and_can_be_verified(world, chain):
    prepare_metformin_scenario(world)
    agent = MedGuardAgent(world.users.admin, audit_chain=chain)
    agent.ask("recommend a redistribution of metformin")

    recorded = agent.ask("record recommendation 1 on the blockchain")
    assert recorded["ok"] and recorded["steps"] == ["analyze_request", "select_tool", "audit_step", "interpret_result", "final_response"]
    receipt = OnChainZKReceipt.objects.get()
    reference = receipt.public_inputs_json["reference"]
    assert reference in recorded["answer"] and receipt.tx_hash in recorded["answer"]
    assert chain.verify(reference, receipt.zk_commitment_hash[2:])["matches"]  # really on the chain
    assert receipt.agent_execution.thread_id == recorded["thread_id"]

    verified = agent.ask(f"verify {reference}")
    assert verified["ok"] and verified["answer"].startswith("VERIFIED")

    receipt.public_inputs_json["operation"]["units"] = 5  # tamper with the database
    receipt.save()
    assert agent.ask(f"verify {reference}")["answer"].startswith("NOT VERIFIED")


def test_only_supervisors_can_record_and_the_agent_does_not_even_offer_it(world, chain):
    prepare_metformin_scenario(world)
    coop = MedGuardAgent(world.users.coop_kas, audit_chain=chain)
    coop.ask("recommend a redistribution of metformin")
    assert "record recommendation" not in coop.ask("recommend a redistribution of metformin")["answer"]
    reply = coop.ask("record recommendation 1")
    assert reply["ok"] is False and "Only a regional auditor or a national administrator" in reply["answer"]
    assert OnChainZKReceipt.objects.count() == 0


@pytest.mark.parametrize("question, expected", [
    ("record recommendation 1", "no recent redistribution recommendation"),  # nothing recommended yet
])
def test_recording_without_a_recommendation_is_refused(world, chain, question, expected):
    reply = ask(world.users.admin, question, chain)
    assert reply["ok"] is False and expected in reply["answer"] and OnChainZKReceipt.objects.count() == 0


def test_recording_asks_which_recommendation_when_there_are_several(world, chain):
    prepare_metformin_scenario(world)
    agent = MedGuardAgent(world.users.admin, audit_chain=chain)
    agent.ask("recommend a redistribution of metformin")
    state_config = {"configurable": {"thread_id": f"medguard:u{world.users.admin.pk}:default"}}
    first = agent.graph.get_state(state_config).values["last_recommendations"][0]
    agent.graph.update_state(state_config, {"last_recommendations": [first, {**first, "units": 5}]})

    assert "Which one?" in agent.ask("record it")["answer"]
    assert "no recommendation number 7" in agent.ask("record recommendation 7")["answer"]
    assert OnChainZKReceipt.objects.count() == 0
    both = agent.ask("record all")
    assert both["ok"] and OnChainZKReceipt.objects.count() == 2


def test_without_a_configured_chain_the_agent_says_so_and_claims_nothing(world):
    prepare_metformin_scenario(world)
    agent = MedGuardAgent(world.users.admin, audit_chain=None)
    agent.ask("recommend a redistribution of metformin")
    reply = agent.ask("record recommendation 1")
    assert reply["ok"] is False and "not configured" in reply["answer"] and "Recorded on the audit blockchain" not in reply["answer"]


def test_a_chain_failure_is_never_reported_as_success(world):
    prepare_metformin_scenario(world)

    class DeadChain:
        def record(self, reference, data_hash):
            from contracts.audit_chain import AuditChainError

            raise AuditChainError("node unreachable")

    agent = MedGuardAgent(world.users.admin, audit_chain=DeadChain())
    agent.ask("recommend a redistribution of metformin")
    reply = agent.ask("record recommendation 1")
    assert reply["ok"] is False and "NOT recorded" in reply["answer"] and "Recorded on the audit blockchain" not in reply["answer"]
    assert OnChainZKReceipt.objects.count() == 0


# =============================================================================================================
# Memory inside one conversation
# =============================================================================================================
def test_a_later_question_can_reuse_the_medication_of_an_earlier_one(world):
    agent = MedGuardAgent(world.users.admin)
    agent.ask("What is the stock of metformin?")
    reply = agent.ask("compare it between regions")  # no medication named
    assert reply["ok"] and "Taken from our earlier conversation: medication" in reply["answer"]
    assert "Regional comparison for Metformin" in reply["answer"]


def test_the_history_keeps_intents_and_answers_but_not_the_raw_question(world):
    agent = MedGuardAgent(world.users.admin)
    agent.ask("stock of metformin, my secret marker is ZZMARKER-123")
    history = agent.history()
    assert [turn["intent"] for turn in history] == [STOCK] and set(history[0]) == {"intent", "answer"}
    state = agent.graph.get_state({"configurable": {"thread_id": f"medguard:u{world.users.admin.pk}:default"}}).values
    assert "ZZMARKER" not in repr(state)


def test_the_history_is_limited(world):
    agent = MedGuardAgent(world.users.admin)
    for _ in range(agent_module.MAX_HISTORY_TURNS + 3):
        agent.ask("stock of metformin")
    assert len(agent.history()) == agent_module.MAX_HISTORY_TURNS
