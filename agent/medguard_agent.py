"""
Tunihara-MedGuard LangGraph agent (Week 3). Guide: docs/WEEK3_LANGGRAPH_BLOCKCHAIN_GUIDE.md

THE WORKFLOW (one question = one pass through the graph, no loops)

    START -> analyze_request -> select_tool --(a tool or audit step is needed)--> execute_tool / audit_step
                                    |                                                   |
                                    +--(question unclear, refused or incomplete)--------+--> interpret_result
                                                                                              -> final_response -> END

    analyze_request   understand the question: intent + codes (medication, node code, governorate ...)
    select_tool       choose the existing Week 2 tool or skill and check that every needed value is present
    execute_tool      run it AS THE LOGGED-IN USER (so Week 1 roles and facility scoping apply)
    audit_step        (only for "record ..." / "verify ...") write or check the blockchain audit entry
    interpret_result  turn the result into a plain answer (only values from the result)
    final_response    save the short memory of the conversation and finish

The only conditional edge is after select_tool: if no tool can run (unknown question, missing value, refusal,
no permission) we skip straight to the answer. Nothing else needs a decision.

WHAT THE AGENT NEVER DOES
  * invent stock values, forecasts or CNAM rules - every number comes from a tool result;
  * see more than the user may see - the tools receive the user and apply the Week 1 scope rules;
  * store the raw question - only intents, codes and answers go into the checkpoint (conversation memory).
"""
import logging
from typing import TypedDict

from django.utils import timezone
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from agent import medguard_answers as answers
from agent.medguard_checkpoint import ConversationError, thread_id_for
from agent.medguard_request import (
    ANOMALY, CNAM_RULES, COMPARE, FORECAST, RECORD_AUDIT, REDISTRIBUTE, STOCK, UNKNOWN, VERIFY_AUDIT,
    QuestionError, analyze_question,
)
from agent.skills.medguard_skills import AnomalyDetectionSkill, ShortageForecastingSkill
from backend.tunisovereign_core.audit import RECORDER_ROLES, AuditError, record_recommendation, verify_recommendation
from backend.tunisovereign_core.models import Medication
from mcp_server import medguard_tools

logger = logging.getLogger(__name__)

MAX_HISTORY_TURNS = 10
MAX_ANSWER_CHARS_IN_MEMORY = 2000
MAX_RECORDS_PER_REQUEST = 10

# Which existing Week 2 tool or skill answers which intent. Nothing is re-implemented here.
TOOLS = {
    "get_medication_stock": medguard_tools.get_medication_stock,
    "compare_regional_inventory": medguard_tools.compare_regional_inventory,
    "recommend_stock_redistribution": medguard_tools.recommend_stock_redistribution,
}
SKILLS = {
    "ShortageForecastingSkill": ShortageForecastingSkill(),
    "AnomalyDetectionSkill": AnomalyDetectionSkill(),
}
TOOL_FOR_INTENT = {
    STOCK: "get_medication_stock",
    FORECAST: "ShortageForecastingSkill",
    ANOMALY: "AnomalyDetectionSkill",
    COMPARE: "compare_regional_inventory",
    REDISTRIBUTE: "recommend_stock_redistribution",
}
AUDIT_STEPS = ("record_audit", "verify_audit")
DEFAULT_HORIZON_DAYS = 14


class AgentState(TypedDict, total=False):
    """Everything the graph remembers. Only simple values, so it can be saved in PostgreSQL."""

    owner_user_id: int       # who owns this conversation
    thread_id: str           # the conversation id (see agent/medguard_checkpoint.py)
    # --- values of the current question (reset at every question)
    request: dict            # intent and codes found in the question
    tool_name: str           # the tool, skill or audit step chosen
    tool_args: dict
    tool_result: dict
    error: str               # a message for the user when no tool could run or a tool failed
    answer: str
    steps: list              # names of the nodes that ran, for the demo and the tests
    # --- the memory that survives from one question to the next
    history: list            # the last turns: {"intent", "answer"}
    context: dict            # last medication and node code, so "what about its forecast?" works
    last_recommendations: list  # the redistribution recommendations of the last answer (for "record ...")


def _new_turn(user_id: int) -> dict:
    return {
        "owner_user_id": user_id, "request": {}, "tool_name": "", "tool_args": {}, "tool_result": {},
        "error": "", "answer": "", "steps": [],
    }


class MedGuardNodes:
    """The six nodes. One object per agent, so every node knows the user and the optional audit chain."""

    def __init__(self, user, audit_chain=None):
        self.user = user
        self.audit_chain = audit_chain
        self.question = ""  # set by MedGuardAgent.ask(); deliberately NOT put in the saved state

    # ------------------------------------------------------------------ node 1
    def analyze_request(self, state: AgentState) -> dict:
        steps = state["steps"] + ["analyze_request"]
        names = list(Medication.objects.values_list("dci_name", flat=True))
        try:
            request = analyze_question(self.question, names)
        except QuestionError as error:
            return {"steps": steps, "request": {"intent": UNKNOWN}, "error": str(error)}

        # Memory: a missing value may come from the earlier conversation, and the answer says so.
        context = state.get("context") or {}
        from_memory = []
        if request["intent"] in (COMPARE, REDISTRIBUTE) and not request["medication"] and context.get("medication"):
            request["medication"] = context["medication"]
            from_memory.append("medication")
        if request["intent"] in (FORECAST, ANOMALY) and not request["node_code"] and context.get("node_code"):
            request["node_code"] = context["node_code"]
            from_memory.append("node code")
        request["from_memory"] = from_memory
        return {"steps": steps, "request": request}

    # ------------------------------------------------------------------ node 2
    def select_tool(self, state: AgentState) -> dict:
        steps = state["steps"] + ["select_tool"]
        if state.get("error"):  # the question was unusable
            return {"steps": steps}
        request = state["request"]
        intent = request["intent"]

        if intent == UNKNOWN:
            return {"steps": steps, "error": answers.HELP_TEXT}
        if intent == CNAM_RULES:
            return {"steps": steps, "error": answers.CNAM_REFUSAL}
        if intent in (RECORD_AUDIT, VERIFY_AUDIT):
            return self._select_audit_step(state, steps)
        return self._select_tool_or_skill(request, steps)

    def _select_tool_or_skill(self, request: dict, steps: list) -> dict:
        intent = request["intent"]
        if intent in (FORECAST, ANOMALY) and not request["node_code"]:
            return {"steps": steps, "error": "Which medication position? Please give its node code, for example KAS-PHA-01-A10BA02 "
                                              "(ask for the stock first to see the node codes you may use)."}
        if intent in (COMPARE, REDISTRIBUTE) and not request["medication"]:
            return {"steps": steps, "error": "Which medication? Give a name from the catalogue (e.g. metformin) or an ATC code (e.g. A10BA02)."}

        if intent == STOCK:
            args = {key: request[key] for key in ("node_code", "facility_code", "medication", "governorate")}
        elif intent == FORECAST:
            args = {"node_code": request["node_code"], "horizon_days": request["horizon_days"] or DEFAULT_HORIZON_DAYS}
        elif intent == ANOMALY:
            args = {"node_code": request["node_code"]}
        else:  # COMPARE and REDISTRIBUTE
            args = {"medication": request["medication"], "governorate": request["governorate"]}
        return {"steps": steps, "tool_name": TOOL_FOR_INTENT[intent], "tool_args": args}

    def _select_audit_step(self, state: AgentState, steps: list) -> dict:
        request = state["request"]
        if self.audit_chain is None:
            return {"steps": steps, "error": "The audit blockchain is not configured on this server (WEB3_RPC_URL / CONTRACT_ADDRESS)."}

        if request["intent"] == VERIFY_AUDIT:
            if not request["reference"]:
                return {"steps": steps, "error": "Which entry? Please give its reference, for example MGA-1A2B3C4D5E6F."}
            return {"steps": steps, "tool_name": "verify_audit", "tool_args": {"reference": request["reference"]}}

        if self.user.role not in RECORDER_ROLES:
            return {"steps": steps, "error": "Only a regional auditor or a national administrator may record audit entries."}
        recommendations = state.get("last_recommendations") or []
        if not recommendations:
            return {"steps": steps, "error": "There is no recent redistribution recommendation in this conversation. Ask for one first."}

        number = request["recommendation_number"]
        if request["record_all"]:
            indices = list(range(len(recommendations)))
        elif number is not None:
            if not 1 <= number <= len(recommendations):
                return {"steps": steps, "error": f"There is no recommendation number {number}. Choose 1 to {len(recommendations)}."}
            indices = [number - 1]
        elif len(recommendations) == 1:
            indices = [0]
        else:
            return {"steps": steps, "error": f"Which one? Say \"record recommendation 1\" (1 to {len(recommendations)}) or \"record all\"."}
        return {"steps": steps, "tool_name": "record_audit", "tool_args": {"indices": indices[:MAX_RECORDS_PER_REQUEST]}}

    # ------------------------------------------------------------------ node 3a
    def execute_tool(self, state: AgentState) -> dict:
        steps = state["steps"] + ["execute_tool"]
        name, args = state["tool_name"], state["tool_args"]
        try:
            if name in SKILLS:
                result = SKILLS[name].execute(self.user, **args)
            else:
                result = TOOLS[name](self.user, **args)
        except Exception:  # noqa: BLE001 - the details are logged, the user gets a safe message
            logger.exception("The tool %s failed unexpectedly", name)
            return {"steps": steps, "error": "The tool failed unexpectedly. The incident was logged."}
        if not result.get("ok"):
            return {"steps": steps, "error": result.get("error", "The tool returned an error.")}
        return {"steps": steps, "tool_result": result}

    # ------------------------------------------------------------------ node 3b
    def audit_step(self, state: AgentState) -> dict:
        steps = state["steps"] + ["audit_step"]
        try:
            if state["tool_name"] == "verify_audit":
                result = verify_recommendation(self.user, self.audit_chain, state["tool_args"]["reference"])
                return {"steps": steps, "tool_result": {"kind": "verified", **result}}
            recommendations = state["last_recommendations"]
            entries = []
            for index in state["tool_args"]["indices"]:
                entries.append(record_recommendation(self.user, self.audit_chain, recommendations[index], state.get("thread_id", "")))
            return {"steps": steps, "tool_result": {"kind": "recorded", "entries": entries}}
        except AuditError as error:
            return {"steps": steps, "error": str(error)}

    # ------------------------------------------------------------------ node 4
    def interpret_result(self, state: AgentState) -> dict:
        steps = state["steps"] + ["interpret_result"]
        if state.get("error"):
            return {"steps": steps, "answer": state["error"]}

        intent = state["request"]["intent"]
        result = state["tool_result"]
        update = {"steps": steps}
        if intent == STOCK:
            text = answers.explain_stock(result)
        elif intent == FORECAST:
            text = answers.explain_forecast(result)
        elif intent == ANOMALY:
            text = answers.explain_anomaly(result)
        elif intent == COMPARE:
            text = answers.explain_compare(result)
        elif intent == REDISTRIBUTE:
            text = answers.explain_redistribution(result, can_record=self.audit_chain is not None and self.user.role in RECORDER_ROLES)
            update["last_recommendations"] = self._remember_recommendations(result)
        elif result["kind"] == "recorded":
            text = answers.explain_recorded(result["entries"])
        else:
            text = answers.explain_verification(result)

        if state["request"].get("from_memory"):
            text += "\n(Taken from our earlier conversation: " + ", ".join(state["request"]["from_memory"]) + ".)"
        update["answer"] = text
        return update

    @staticmethod
    def _remember_recommendations(result: dict) -> list:
        """Keep the recommendations (no patient data in them) so that "record recommendation 1" can use them later."""
        now = timezone.now().isoformat()
        return [
            {"medication": result["medication"], "from_facility": item["from_facility"], "to_facility": item["to_facility"],
             "units": item["units"], "recommended_at": now}
            for item in result["recommendations"]
        ]

    # ------------------------------------------------------------------ node 5
    def final_response(self, state: AgentState) -> dict:
        history = list(state.get("history") or [])
        history.append({"intent": state["request"].get("intent", UNKNOWN), "answer": state["answer"][:MAX_ANSWER_CHARS_IN_MEMORY]})

        context = dict(state.get("context") or {})
        if not state.get("error"):
            for key in ("medication", "node_code"):
                if state["request"].get(key):
                    context[key] = state["request"][key]
        return {
            "steps": state["steps"] + ["final_response"],
            "history": history[-MAX_HISTORY_TURNS:],
            "context": context,
            "tool_result": {},  # the big result is not needed in the memory
        }


def route_after_selection(state: AgentState) -> str:
    """The only decision of the graph."""
    if state.get("error"):
        return "interpret_result"  # nothing to run: explain or ask for the missing value
    if state["tool_name"] in AUDIT_STEPS:
        return "audit_step"
    return "execute_tool"


def build_graph(nodes: MedGuardNodes, checkpointer):
    graph = StateGraph(AgentState)
    graph.add_node("analyze_request", nodes.analyze_request)
    graph.add_node("select_tool", nodes.select_tool)
    graph.add_node("execute_tool", nodes.execute_tool)
    graph.add_node("audit_step", nodes.audit_step)
    graph.add_node("interpret_result", nodes.interpret_result)
    graph.add_node("final_response", nodes.final_response)

    graph.add_edge(START, "analyze_request")
    graph.add_edge("analyze_request", "select_tool")
    graph.add_conditional_edges("select_tool", route_after_selection, ["execute_tool", "audit_step", "interpret_result"])
    graph.add_edge("execute_tool", "interpret_result")
    graph.add_edge("audit_step", "interpret_result")
    graph.add_edge("interpret_result", "final_response")
    graph.add_edge("final_response", END)
    return graph.compile(checkpointer=checkpointer)


class MedGuardAgent:
    """
    One agent = one logged-in user. Create it for a request, ask, and throw it away.

        with postgres_checkpointer() as saver:
            agent = MedGuardAgent(user, saver, audit_chain)
            reply = agent.ask("Recommend a redistribution for metformin")
    """

    def __init__(self, user, checkpointer=None, audit_chain=None):
        self.user = user
        self.nodes = MedGuardNodes(user, audit_chain)
        self.graph = build_graph(self.nodes, checkpointer or MemorySaver())

    def ask(self, question: str, conversation_label: str = "default") -> dict:
        """Returns {"ok", "answer", "intent", "tool", "steps", "thread_id"}. Never raises for a normal user mistake."""
        try:
            thread_id = thread_id_for(self.user, conversation_label)
        except ConversationError as error:
            return {"ok": False, "answer": str(error), "intent": UNKNOWN, "tool": "", "steps": [], "thread_id": ""}
        config = {"configurable": {"thread_id": thread_id}}

        # Second lock after the thread id: a saved conversation that belongs to someone else is never continued.
        saved_owner = self.graph.get_state(config).values.get("owner_user_id")
        if saved_owner is not None and saved_owner != self.user.pk:
            return {"ok": False, "answer": "This conversation does not belong to your account.", "intent": UNKNOWN,
                    "tool": "", "steps": [], "thread_id": thread_id}

        self.nodes.question = question
        try:
            state = self.graph.invoke({**_new_turn(self.user.pk), "thread_id": thread_id}, config)
        except Exception:  # noqa: BLE001
            logger.exception("The MedGuard agent failed")
            return {"ok": False, "answer": "The agent failed unexpectedly. The incident was logged.", "intent": UNKNOWN,
                    "tool": "", "steps": [], "thread_id": thread_id}
        finally:
            self.nodes.question = ""
        return {
            "ok": not state.get("error"),
            "answer": state["answer"],
            "intent": state["request"].get("intent", UNKNOWN),
            "tool": state.get("tool_name", ""),
            "steps": state["steps"],
            "thread_id": thread_id,
        }

    def history(self, conversation_label: str = "default") -> list:
        """The remembered turns of one of THIS user's conversations."""
        config = {"configurable": {"thread_id": thread_id_for(self.user, conversation_label)}}
        return list(self.graph.get_state(config).values.get("history") or [])
