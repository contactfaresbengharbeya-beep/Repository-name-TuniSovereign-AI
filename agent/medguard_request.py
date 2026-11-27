"""
Week 3 agent - step 1: understand the user's question.

`analyze_question` turns a sentence into a small dictionary:
    {"intent": "FORECAST", "node_code": "KAS-PHA-01-A10BA02", "medication": "", "governorate": "", ...}

It uses plain keyword rules, on purpose:
  * the same question always gives the same answer (easy to test and to explain),
  * nothing is guessed: a value that is not in the question stays empty and the agent asks for it,
  * no language model can invent a stock number, a forecast or a CNAM rule at this step.
(A language model could later replace this one function without changing the rest of the graph.)
"""
import re

from backend.tunisovereign_core.constants import GOVERNORATES

MAX_QUESTION_LENGTH = 500

# The things the agent can do. Each one maps to ONE existing Week 2 tool or skill (see medguard_agent.py).
STOCK = "STOCK"
FORECAST = "FORECAST"
ANOMALY = "ANOMALY"
COMPARE = "COMPARE"
REDISTRIBUTE = "REDISTRIBUTE"
RECORD_AUDIT = "RECORD_AUDIT"
VERIFY_AUDIT = "VERIFY_AUDIT"
CNAM_RULES = "CNAM_RULES"  # not supported on purpose: we hold no official CNAM rules
UNKNOWN = "UNKNOWN"

# Checked in this order: the first group with a matching keyword wins.
INTENT_KEYWORDS = [
    (CNAM_RULES, ("cnam", "eligib", "reimburs", "remboursement")),
    (VERIFY_AUDIT, ("verify", "check the audit", "tamper")),
    (RECORD_AUDIT, ("record", "audit", "blockchain", "anchor")),
    (REDISTRIBUTE, ("redistribut", "transfer", "rebalanc")),
    (COMPARE, ("compare", "comparison", "versus", " vs ")),
    (ANOMALY, ("anomal", "unusual", "suspicious", "irregular", "strange")),
    (FORECAST, ("shortage", "run out", "runs out", "forecast", "how long", "days left", "days of")),
    (STOCK, ("stock", "inventory", "how many", "available", "units")),
]

NODE_CODE_RE = re.compile(r"\b[A-Za-z]{2,5}-[A-Za-z]{2,5}-\d{2}-[A-Za-z]\d{2}[A-Za-z]{2}\d{2}\b")
FACILITY_CODE_RE = re.compile(r"\b[A-Za-z]{2,5}-[A-Za-z]{2,5}-\d{2}\b(?!-)")
ATC_CODE_RE = re.compile(r"\b[A-Za-z]\d{2}[A-Za-z]{2}\d{2}\b")
REFERENCE_RE = re.compile(r"\bMGA-[0-9A-Fa-f]{12}\b")
DAYS_RE = re.compile(r"\b(\d{1,3})\s*-?\s*days?\b", re.IGNORECASE)
NUMBER_AFTER_RECOMMENDATION_RE = re.compile(r"recommendation\s*(?:number|no\.?|#)?\s*(\d{1,2})", re.IGNORECASE)


class QuestionError(Exception):
    """The question cannot be used at all (empty, too long, not text)."""


def _find_intent(lowered: str) -> str:
    for intent, keywords in INTENT_KEYWORDS:
        if any(keyword in lowered for keyword in keywords):
            return intent
    return UNKNOWN


def _find_governorate(lowered: str) -> str:
    for name in GOVERNORATES:
        if re.search(r"\b" + re.escape(name.replace("_", " ").lower()) + r"\b", lowered):
            return name
    return ""


def _find_medication(question: str, lowered: str, medication_names: list) -> str:
    """An ATC code (A10BA02) or a medication name that exists in our catalogue (e.g. metformin)."""
    node_code = NODE_CODE_RE.search(question)
    text_without_node_code = question.replace(node_code.group(0), " ") if node_code else question
    atc = ATC_CODE_RE.search(text_without_node_code)
    if atc:
        return atc.group(0).upper()
    for name in medication_names:
        if name.lower() in lowered:
            return name
    return ""


def analyze_question(question, medication_names: list = ()) -> dict:
    """
    `medication_names` are the names of the medications in the catalogue (the agent reads them from the database),
    so that "metformin" is recognised without hard-coding any list here.
    """
    if not isinstance(question, str) or not question.strip():
        raise QuestionError("Please type a question about medication stock or shortages.")
    if len(question) > MAX_QUESTION_LENGTH:
        raise QuestionError(f"The question is too long (maximum {MAX_QUESTION_LENGTH} characters).")

    question = question.strip()
    lowered = " " + question.lower() + " "
    # Longer names first, so "insulin glargine" is preferred over "insulin".
    names = sorted(medication_names, key=len, reverse=True)

    node_code = NODE_CODE_RE.search(question)
    facility_code = FACILITY_CODE_RE.search(question)
    days = DAYS_RE.search(question)
    reference = REFERENCE_RE.search(question)
    recommendation_number = NUMBER_AFTER_RECOMMENDATION_RE.search(question)

    return {
        "intent": _find_intent(lowered),
        "node_code": node_code.group(0).upper() if node_code else "",
        "facility_code": facility_code.group(0).upper() if facility_code else "",
        "medication": _find_medication(question, lowered, names),
        "governorate": _find_governorate(lowered),
        "horizon_days": int(days.group(1)) if days else None,
        "reference": reference.group(0).upper() if reference else "",
        "record_all": bool(re.search(r"\ball\b", lowered)),
        "recommendation_number": int(recommendation_number.group(1)) if recommendation_number else None,
    }
