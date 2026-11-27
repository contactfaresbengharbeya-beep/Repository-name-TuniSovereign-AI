"""Tests for the three Week 2 skills: forecasting, anomaly detection and prescription validation."""
import json
from datetime import timedelta

import pytest
from django.utils import timezone

from agent.skills.medguard_skills import (
    AnomalyDetectionSkill,
    PrescriptionValidationSkill,
    ShortageForecastingSkill,
)
from backend.tunisovereign_core.models import Prescription

from .week2_helpers import add_history

NODE = "KAS-PHA-01-A10BA02"


# =============================================================================================================
# Skill 1 - shortage forecasting
# =============================================================================================================
def test_forecasting_skill_returns_stock_forecast_and_advice(world):
    add_history(world.inv.kas1_met, hours=72, units_per_hour=5.0, current_stock=240)  # about 2 days left
    result = ShortageForecastingSkill().execute(world.users.coop_kas, NODE, horizon_days=7)
    assert result["ok"] and result["skill"] == "ShortageForecastingSkill"
    assert result["risk_level"] == "CRITICAL" and "Urgent" in result["recommended_action"]
    assert result["stock"]["current_stock_units"] == 240.0
    assert result["forecast"]["forecast"]["days_remaining"] < 3
    assert [s.split()[0] for s in result["steps"]] == ["Validated", "Read", "Calculated", "Translated"]


def test_forecasting_skill_reports_unknown_risk_without_data(world):
    result = ShortageForecastingSkill().execute(world.users.admin, "KAS-HOP-01-A10BA02")
    assert result["ok"] and result["risk_level"] == "UNKNOWN"
    assert "Not enough clean data" in result["recommended_action"]


def test_forecasting_skill_errors_are_understandable_and_respect_scope(world):
    skill = ShortageForecastingSkill()
    add_history(world.inv.sfa_met, hours=72)
    out_of_scope = skill.execute(world.users.coop_kas, "SFA-HOP-01-A10BA02")
    assert out_of_scope["ok"] is False and "No medication position" in out_of_scope["error"]
    assert skill.execute(world.users.admin, "bad code!")["ok"] is False
    assert skill.execute(world.users.admin, NODE, horizon_days=0)["ok"] is False
    assert skill.execute(None, NODE)["ok"] is False


# =============================================================================================================
# Skill 2 - anomaly detection
# =============================================================================================================
def test_anomaly_skill_flags_spike_and_asks_for_human_review(world):
    add_history(world.inv.kas1_met, hours=120, units_per_hour=3.0, current_stock=500, spike_at=100, spike_units=60.0)
    result = AnomalyDetectionSkill().execute(world.users.auditor_kas, NODE)
    assert result["ok"] and result["status"] == "OK"
    assert result["needs_human_review"] is True and result["unusual_hours"] >= 1
    assert result["anomalies"][0]["anomaly_score"] > 0.5
    assert "above 0.5 = unusual" in result["guidance"]
    assert "not prove fraud" in result["disclaimer"]


def test_anomaly_skill_with_too_little_data_needs_no_review(world):
    add_history(world.inv.kas1_met, hours=12)
    result = AnomalyDetectionSkill().execute(world.users.admin, NODE)
    assert result["ok"] and result["status"] == "INSUFFICIENT_DATA"
    assert result["needs_human_review"] is False and result["anomalies"] == []


def test_anomaly_skill_errors(world):
    skill = AnomalyDetectionSkill()
    add_history(world.inv.sfa_met, hours=72)
    assert skill.execute(world.users.coop_kas, "SFA-HOP-01-A10BA02")["ok"] is False  # out of scope
    assert skill.execute(world.users.admin, "???")["ok"] is False
    assert skill.execute(world.users.admin, NODE, lookback_hours=1)["ok"] is False


# =============================================================================================================
# Skill 3 - prescription validation
# =============================================================================================================
def valid_prescription(**changes):
    data = {
        "facility_code": "KAS-PHA-01",
        "atc_code": "A10BA02",
        "issued_at": (timezone.now() - timedelta(days=1)).isoformat(),
        "patient_pseudonym": "c" * 64,
        "quantity_units": 2,
        "cnam_coverage_category": "CHRONIC_FULL",
        "eligibility_valid_until": (timezone.now() + timedelta(days=90)).date().isoformat(),
    }
    data.update(changes)
    return data


def codes(result):
    return {issue["code"] for issue in result["issues"]}


def test_a_complete_prescription_is_valid(world):
    result = PrescriptionValidationSkill().execute(world.users.coop_kas, valid_prescription())
    assert result["ok"] and result["is_valid"] is True and result["needs_review"] is False
    assert result["issues"] == [] and "not official CNAM" in result["disclaimer"]


@pytest.mark.parametrize("changes, expected_code", [
    ({"patient_pseudonym": "Mohamed Ben Ali"}, "BAD_PSEUDONYM"),      # a real name must never be accepted
    ({"patient_pseudonym": "12345678"}, "BAD_PSEUDONYM"),             # neither an ID number
    ({"patient_pseudonym": "C" * 64}, "BAD_PSEUDONYM"),               # must be lowercase hex
    ({"facility_code": "SFA-HOP-01"}, "UNKNOWN_FACILITY"),            # outside the pharmacist's scope
    ({"facility_code": "NOPE-99"}, "UNKNOWN_FACILITY"),
    ({"atc_code": "Z99ZZ99"}, "UNKNOWN_MEDICATION"),
    ({"quantity_units": 0}, "BAD_QUANTITY"),
    ({"quantity_units": -3}, "BAD_QUANTITY"),
    ({"quantity_units": 500}, "BAD_QUANTITY"),
    ({"quantity_units": "two"}, "BAD_QUANTITY"),
    ({"issued_at": "last tuesday"}, "BAD_DATE"),
    ({"issued_at": "2026-11-01T10:00:00"}, "BAD_DATE"),               # no time zone
    ({"issued_at": (timezone.now() + timedelta(days=3)).isoformat()}, "FUTURE_ISSUE_DATE"),
    ({"cnam_coverage_category": "VIP"}, "BAD_COVERAGE_CATEGORY"),
    ({"eligibility_valid_until": "2000-01-01"}, "ELIGIBILITY_EXPIRED"),
    ({"eligibility_valid_until": "soon"}, "BAD_DATE"),
])
def test_rule_violations_are_reported_with_a_code(world, changes, expected_code):
    result = PrescriptionValidationSkill().execute(world.users.coop_kas, valid_prescription(**changes))
    assert result["ok"] and result["is_valid"] is False
    assert expected_code in codes(result)


def test_missing_fields_are_listed(world):
    data = valid_prescription()
    del data["quantity_units"], data["patient_pseudonym"]
    result = PrescriptionValidationSkill().execute(world.users.coop_kas, data)
    assert result["is_valid"] is False
    missing = [i["message"] for i in result["issues"] if i["code"] == "MISSING_FIELD"]
    assert any("quantity_units" in m for m in missing) and any("patient_pseudonym" in m for m in missing)


def test_warnings_need_review_but_do_not_make_the_record_invalid(world):
    data = valid_prescription(cnam_coverage_category="NOT_COVERED")
    del data["eligibility_valid_until"]
    result = PrescriptionValidationSkill().execute(world.users.coop_kas, data)
    assert result["is_valid"] is True and result["needs_review"] is True
    assert codes(result) == {"NOT_COVERED", "ELIGIBILITY_UNKNOWN"}


def test_possible_duplicate_is_a_warning_for_human_review(world):
    Prescription.objects.create(
        facility=world.kas1, medication=world.metformin, issued_at=timezone.now() - timedelta(days=2),
        patient_pseudonym="c" * 64, quantity_units=1,
    )
    result = PrescriptionValidationSkill().execute(world.users.coop_kas, valid_prescription())
    assert result["is_valid"] is True and result["needs_review"] is True
    assert codes(result) == {"POSSIBLE_DUPLICATE"}
    # an earlier prescription far outside the 3-day window is not a duplicate
    Prescription.objects.all().update(issued_at=timezone.now() - timedelta(days=30))
    assert "POSSIBLE_DUPLICATE" not in codes(PrescriptionValidationSkill().execute(world.users.coop_kas, valid_prescription()))


def test_duplicate_check_only_looks_at_prescriptions_the_user_may_see(world):
    # The earlier prescription was issued at the Sfax hospital: a Kasserine pharmacist must not learn about it.
    Prescription.objects.create(
        facility=world.sfa, medication=world.metformin, issued_at=timezone.now() - timedelta(days=2),
        patient_pseudonym="c" * 64, quantity_units=1,
    )
    pharmacist = PrescriptionValidationSkill().execute(world.users.coop_kas, valid_prescription())
    assert "POSSIBLE_DUPLICATE" not in codes(pharmacist)
    assert "only prescriptions inside your access scope" in pharmacist["duplicate_check_scope"]
    admin = PrescriptionValidationSkill().execute(world.users.admin, valid_prescription())
    assert "POSSIBLE_DUPLICATE" in codes(admin) and admin["duplicate_check_scope"] == "all facilities"


def test_output_never_contains_the_full_pseudonym_or_free_text_identity(world):
    result = PrescriptionValidationSkill().execute(world.users.coop_kas, valid_prescription(patient_pseudonym="c" * 64))
    assert result["patient_pseudonym_prefix"] == "cccccccc"
    assert "c" * 64 not in json.dumps(result)
    bad = PrescriptionValidationSkill().execute(world.users.coop_kas, valid_prescription(patient_pseudonym="Mohamed Ben Ali"))
    assert "Mohamed" not in json.dumps(bad) and bad["patient_pseudonym_prefix"] is None


def test_validation_never_stores_anything(world):
    PrescriptionValidationSkill().execute(world.users.coop_kas, valid_prescription())
    assert Prescription.objects.count() == 0


def test_skill_rejects_bad_callers_and_bad_payloads(world):
    skill = PrescriptionValidationSkill()
    assert skill.execute(world.users.coop_kas, "not a dict")["ok"] is False
    assert skill.execute(world.users.coop_kas, None)["ok"] is False
    assert skill.execute(None, valid_prescription())["ok"] is False
    world.users.coop_kas.is_active = False
    assert skill.execute(world.users.coop_kas, valid_prescription())["ok"] is False
