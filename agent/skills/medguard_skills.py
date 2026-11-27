"""
Tunihara-MedGuard agent skills (Week 2). Documentation: agent/skills/MEDGUARD_SKILLS.md

A skill is a small, named procedure with a fixed list of steps and a structured result. The Week 3 agent will
call these. They reuse the tool functions in mcp_server/medguard_tools.py so there is one implementation
of every calculation. (The older water/Darja skills in tunisovereign_skills.py are untouched.)

Every skill:  execute(user, ...) -> dict   with keys  skill, ok, steps, ... and an "error" text when ok is False.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from backend.tunisovereign_core.models import HealthcareFacility, Medication, Prescription
from backend.tunisovereign_core.scope import scoped
from mcp_server import medguard_tools as tools

PSEUDONYM_RE = re.compile(r"^[0-9a-f]{64}$")

# DATA SANITY limits chosen by our team. They are NOT official CNAM rules.
MAX_REASONABLE_QUANTITY = 50
DUPLICATE_WINDOW_DAYS = 3


def _failure(skill_name: str, steps: list, message: str) -> dict:
    return {"skill": skill_name, "ok": False, "steps": steps, "error": message}


def _issue(code: str, severity: str, message: str) -> dict:
    """One finding of the prescription validation (severity is "error" or "warning")."""
    return {"code": code, "severity": severity, "message": message}


# =============================================================================================================
# Skill 1 - Medication shortage forecasting
# =============================================================================================================
@dataclass
class ShortageForecastingSkill:
    """
    Purpose:   tell a planner how long the stock of one medication position will last.
    Inputs:    user (the caller), node_code (e.g. "KAS-PHA-01-A10BA02"), horizon_days (1-90, default 14).
    Rules:     node_code must be visible to the user; at least 24 recorded hours are needed, otherwise the
               result says INSUFFICIENT_DATA instead of guessing.
    Steps:     1) validate input  2) read current stock  3) calculate demand and days remaining
               4) translate the risk level into a plain recommendation.
    Output:    skill, ok, steps, stock, forecast (observed values and forecast values kept apart),
               risk_level, recommended_action.
    Errors:    ok=False with an "error" message (bad input, unknown/not visible node, ...).
    """

    skill_name: str = "ShortageForecastingSkill"

    ADVICE = {
        "CRITICAL": "Urgent: stock may run out within 3 days. Check deliveries and ask for redistribution now.",
        "HIGH": "Stock may run out within a week. Plan a delivery or a transfer from another facility.",
        "MEDIUM": "Stock should last the next days but may run out inside the forecast horizon. Keep watching.",
        "LOW": "No shortage expected inside the forecast horizon.",
        "UNKNOWN": "Not enough clean data to judge. Collect more readings before deciding.",
    }

    def execute(self, user, node_code: str, horizon_days: int = 14) -> dict:
        steps = ["Validated the input"]
        stock = tools.get_medication_stock(user, node_code=node_code, limit=1)
        if not stock["ok"]:
            return _failure(self.skill_name, steps, stock["error"])
        if stock["count"] == 0:
            return _failure(self.skill_name, steps, "No medication position with that node_code is visible to your account.")
        steps.append("Read the current stock")

        forecast = tools.forecast_medication_shortage(user, node_code, horizon_days=horizon_days)
        if not forecast["ok"]:
            return _failure(self.skill_name, steps, forecast["error"])
        steps.append("Calculated demand and days remaining")

        risk = forecast["risk_level"]
        steps.append("Translated the risk level into a recommendation")
        return {
            "skill": self.skill_name,
            "ok": True,
            "steps": steps,
            "stock": stock["positions"][0],
            "forecast": {key: forecast[key] for key in ("status", "observed", "forecast", "explanation", "assumptions")},
            "risk_level": risk,
            "recommended_action": self.ADVICE[risk],
        }


# =============================================================================================================
# Skill 2 - Medication anomaly detection
# =============================================================================================================
@dataclass
class AnomalyDetectionSkill:
    """
    Purpose:   find unusual consumption, dispensing or stock movements of one medication position.
    Inputs:    user, node_code, lookback_hours (24-720, default 168 = one week).
    Rules:     at least 48 clean hourly records are required (otherwise INSUFFICIENT_DATA).
    Steps:     1) validate input  2) load clean hourly records  3) learn this position's normal behaviour
               with IsolationForest  4) flag unusual hours and explain them  5) add reading guidance.
    Reading the anomaly score: it is roughly 0.35-0.45 for normal hours. Above about 0.5 an hour is unusual,
               and above about 0.6 it is strongly unusual. Higher always means "more different from normal".
    Output:    skill, ok, steps, status, anomalies (score + explanation + observed numbers),
               needs_human_review, guidance, disclaimer.
    Errors:    ok=False with an "error" message.
    A flagged hour is a reason to LOOK, never a proof of fraud.
    """

    skill_name: str = "AnomalyDetectionSkill"

    SCORE_GUIDE = "About 0.35-0.45 = normal, above 0.5 = unusual, above 0.6 = strongly unusual. Higher = more unusual."

    def execute(self, user, node_code: str, lookback_hours: int = 168) -> dict:
        steps = ["Validated the input"]
        analysis = tools.analyze_medication_anomaly(user, node_code, lookback_hours=lookback_hours)
        if not analysis["ok"]:
            return _failure(self.skill_name, steps, analysis["error"])
        steps += ["Loaded clean hourly records", "Trained IsolationForest on the position's own history"]

        if analysis["status"] != "OK":
            return {
                "skill": self.skill_name, "ok": True, "steps": steps, "status": analysis["status"],
                "anomalies": [], "needs_human_review": False, "message": analysis["message"],
                "guidance": self.SCORE_GUIDE, "disclaimer": analysis["disclaimer"],
            }
        steps += ["Flagged unusual hours and explained them", "Added guidance for reading the scores"]
        return {
            "skill": self.skill_name,
            "ok": True,
            "steps": steps,
            "status": "OK",
            "unusual_hours": analysis["unusual_hours"],
            "anomalies": analysis["anomalies"],
            "needs_human_review": analysis["unusual_hours"] > 0,
            "guidance": self.SCORE_GUIDE,
            "disclaimer": analysis["disclaimer"],
        }


# =============================================================================================================
# Skill 3 - Prescription validation (data rules only, no official CNAM rules)
# =============================================================================================================
@dataclass
class PrescriptionValidationSkill:
    """
    Purpose:   check that a (synthetic, pseudonymised) prescription record is complete and consistent
               BEFORE it is stored, and warn about a possible duplicate.
    Inputs:    user and a dict "prescription" with: facility_code, atc_code, issued_at (ISO date-time with
               time zone), patient_pseudonym (64 lowercase hex characters), quantity_units,
               cnam_coverage_category, and optionally eligibility_valid_until (YYYY-MM-DD).
    Rules (all based on data we hold - NONE of them is an official CNAM eligibility rule):
               * every required field is present
               * patient_pseudonym is a 64-char hex pseudonym (names, ID numbers... are refused)
               * the facility exists and is inside the user's scope; the medication exists
               * quantity is a number above 0 and at most 50 (our data-sanity limit)
               * issued_at is a valid date-time that is not in the future
               * coverage category is one of the categories stored in the project
               * eligibility_valid_until (if given) is not before the issue date
               * WARNING: same pseudonym + same medication within 3 days (possible duplicate, needs review)
    Steps:     1) check fields  2) look up facility and medication  3) check numbers and dates
               4) check eligibility snapshot  5) look for a possible duplicate  6) build the verdict.
    Output:    skill, ok, steps, is_valid (no errors), needs_review (warnings present), issues (code, severity,
               message), duplicate_check_scope, disclaimer. The pseudonym is shown shortened.
    Errors:    ok=False only when the input is not even a dict; all rule problems are listed in "issues".
    """

    skill_name: str = "PrescriptionValidationSkill"

    REQUIRED_FIELDS = (
        "facility_code", "atc_code", "issued_at", "patient_pseudonym", "quantity_units", "cnam_coverage_category",
    )
    DISCLAIMER = (
        "These checks only test data quality and possible duplicates. They are not official CNAM eligibility rules "
        "and cannot decide whether a patient is entitled to reimbursement."
    )

    def execute(self, user, prescription: dict) -> dict:
        steps = []
        if user is None or not getattr(user, "is_authenticated", False) or not user.is_active:
            return _failure(self.skill_name, steps, "Authentication required.")
        if not isinstance(prescription, dict):
            return _failure(self.skill_name, steps, "prescription must be a dictionary of fields.")

        issues = []  # every check below adds its findings to this list

        steps.append("Checked required fields")
        missing = self._check_required_fields(prescription, issues)
        pseudonym = self._check_pseudonym(prescription, missing, issues)

        steps.append("Looked up facility and medication")
        medication = self._check_facility_and_medication(user, prescription, missing, issues)

        steps.append("Checked quantity and dates")
        self._check_quantity(prescription, missing, issues)
        issued_at = self._check_issue_date(prescription, missing, issues)

        steps.append("Checked the eligibility snapshot")
        self._check_eligibility(prescription, missing, issued_at, issues)

        steps.append("Looked for a possible duplicate")
        self._check_possible_duplicate(user, pseudonym, medication, issued_at, issues)

        steps.append("Built the verdict")
        return self._build_verdict(user, steps, issues, pseudonym)

    # ------------------------------------------------------------------ one small method per group of rules
    def _check_required_fields(self, prescription: dict, issues: list) -> list:
        """Returns the names of the missing fields (later checks skip fields that are missing)."""
        missing = [name for name in self.REQUIRED_FIELDS if prescription.get(name) in (None, "")]
        for name in missing:
            issues.append(_issue("MISSING_FIELD", "error", f"Required field '{name}' is missing."))
        return missing

    @staticmethod
    def _check_pseudonym(prescription: dict, missing: list, issues: list):
        """Returns the pseudonym if it is valid, otherwise None. Anything else (a name, an ID number...) is refused."""
        pseudonym = prescription.get("patient_pseudonym")
        if "patient_pseudonym" in missing:
            return None
        if isinstance(pseudonym, str) and PSEUDONYM_RE.match(pseudonym):
            return pseudonym
        issues.append(_issue(
            "BAD_PSEUDONYM", "error",
            "patient_pseudonym must be a 64-character lowercase hex pseudonym. Real names or ID numbers are never accepted.",
        ))
        return None

    @staticmethod
    def _check_facility_and_medication(user, prescription: dict, missing: list, issues: list):
        """The facility must exist AND be inside the user's scope; the medication must exist. Returns the medication."""
        if "facility_code" not in missing:
            visible_facilities = scoped(HealthcareFacility.objects.all(), user, "")
            if not visible_facilities.filter(code=str(prescription["facility_code"])).exists():
                issues.append(_issue("UNKNOWN_FACILITY", "error", "The facility does not exist or is outside your access scope."))

        medication = None
        if "atc_code" not in missing:
            medication = Medication.objects.filter(atc_code=str(prescription["atc_code"]).upper()).first()
            if medication is None:
                issues.append(_issue("UNKNOWN_MEDICATION", "error", "No medication with that ATC code exists in the catalogue."))
        return medication

    @staticmethod
    def _check_quantity(prescription: dict, missing: list, issues: list) -> None:
        if "quantity_units" in missing:
            return
        quantity = prescription["quantity_units"]
        is_number = isinstance(quantity, (int, float)) and not isinstance(quantity, bool)
        if not is_number or not 0 < quantity <= MAX_REASONABLE_QUANTITY:
            issues.append(_issue(
                "BAD_QUANTITY", "error", f"quantity_units must be a number above 0 and at most {MAX_REASONABLE_QUANTITY}."
            ))

    @staticmethod
    def _check_issue_date(prescription: dict, missing: list, issues: list):
        """Returns the issue date-time, or None when it is unreadable."""
        if "issued_at" in missing:
            return None
        try:
            issued_at = parse_datetime(str(prescription["issued_at"]))
        except ValueError:
            issued_at = None
        if issued_at is None or timezone.is_naive(issued_at):
            issues.append(_issue(
                "BAD_DATE", "error", "issued_at must be an ISO date-time with a time zone, e.g. 2026-11-20T09:30:00+01:00."
            ))
            return None
        if issued_at > timezone.now() + timedelta(minutes=5):
            issues.append(_issue("FUTURE_ISSUE_DATE", "error", "issued_at lies in the future."))
        return issued_at

    @staticmethod
    def _check_eligibility(prescription: dict, missing: list, issued_at, issues: list) -> None:
        """Checks the coverage category and the eligibility date. These are DATA checks, not CNAM rules."""
        category = prescription.get("cnam_coverage_category")
        if "cnam_coverage_category" not in missing and category not in Prescription.CoverageCategory.values:
            allowed = ", ".join(Prescription.CoverageCategory.values)
            issues.append(_issue("BAD_COVERAGE_CATEGORY", "error", "cnam_coverage_category must be one of: " + allowed))
        elif category == Prescription.CoverageCategory.NOT_COVERED:
            issues.append(_issue("NOT_COVERED", "warning", "The record is marked as not covered."))

        valid_until = prescription.get("eligibility_valid_until")
        if valid_until in (None, ""):
            issues.append(_issue("ELIGIBILITY_UNKNOWN", "warning", "No eligibility_valid_until date was given."))
        elif issued_at is not None:
            try:
                if datetime.fromisoformat(str(valid_until)).date() < issued_at.date():
                    issues.append(_issue("ELIGIBILITY_EXPIRED", "error", "eligibility_valid_until is before the issue date."))
            except ValueError:
                issues.append(_issue("BAD_DATE", "error", "eligibility_valid_until must look like 2026-12-31."))

    @staticmethod
    def _check_possible_duplicate(user, pseudonym, medication, issued_at, issues: list) -> None:
        """Same pseudonym + same medication within 3 days. Only prescriptions the user may see are searched."""
        if not (pseudonym and medication is not None and issued_at is not None):
            return
        window = timedelta(days=DUPLICATE_WINDOW_DAYS)
        similar = scoped(Prescription.objects.all(), user, "facility").filter(
            patient_pseudonym=pseudonym, medication=medication,
            issued_at__gte=issued_at - window, issued_at__lte=issued_at + window,
        ).count()
        if similar:
            issues.append(_issue(
                "POSSIBLE_DUPLICATE", "warning",
                f"{similar} prescription(s) with the same pseudonym and medication exist within {DUPLICATE_WINDOW_DAYS} days. "
                "A person should review this.",
            ))

    def _build_verdict(self, user, steps: list, issues: list, pseudonym) -> dict:
        has_error = any(issue["severity"] == "error" for issue in issues)
        has_warning = any(issue["severity"] == "warning" for issue in issues)
        sees_everything = user.role in ("NATIONAL_ADMIN", "AGENT_SERVICE")
        return {
            "skill": self.skill_name,
            "ok": True,
            "steps": steps,
            "is_valid": not has_error,
            "needs_review": has_warning,
            "issues": issues,
            "patient_pseudonym_prefix": pseudonym[:8] if pseudonym else None,
            "duplicate_check_scope": "all facilities" if sees_everything else "only prescriptions inside your access scope",
            "disclaimer": self.DISCLAIMER,
        }
