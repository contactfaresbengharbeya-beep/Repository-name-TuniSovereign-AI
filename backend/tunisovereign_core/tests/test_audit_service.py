"""
Week 3 tests - the Django audit service (backend/tunisovereign_core/audit.py):
who may record, what is hashed, what is stored in PostgreSQL, and how tampering is detected.
"""
import pytest

from backend.tunisovereign_core.audit import (
    AuditError, canonical_json, hash_operation, normalize_units, record_recommendation, verify_recommendation,
)
from backend.tunisovereign_core.models import AgentLoopExecution, OnChainZKReceipt
from contracts.audit_chain import AuditChain, AuditChainError

from .week3_helpers import sample_recommendation


@pytest.fixture(scope="module")
def chain():
    return AuditChain.local_test_chain()


# =============================================================================================================
# Hashing
# =============================================================================================================
def test_the_same_data_always_gives_the_same_hash():
    first = {"reference": "MGA-1", "units": 40, "medication": "Metformin"}
    second = {"medication": "Metformin", "units": 40, "reference": "MGA-1"}  # other key order
    assert hash_operation(first) == hash_operation(second)
    assert len(hash_operation(first)) == 64


def test_any_changed_field_changes_the_hash():
    base = {"reference": "MGA-1", "units": 40, "from_facility": "A", "to_facility": "B"}
    for field, value in (("units", 41), ("from_facility", "C"), ("to_facility", "C"), ("reference", "MGA-2")):
        assert hash_operation({**base, field: value}) != hash_operation(base)


def test_whole_numbers_hash_the_same_whether_int_or_float():
    assert normalize_units(40.0) == 40 and isinstance(normalize_units(40.0), int)
    assert normalize_units(40.12345) == 40.123
    assert canonical_json({"units": normalize_units(40.0)}) == '{"units":40}'


# =============================================================================================================
# Recording
# =============================================================================================================
def test_a_supervisor_records_a_recommendation(world, chain):
    result = record_recommendation(world.users.admin, chain, sample_recommendation(), thread_id="medguard:u1:default")
    assert result["ok"] and result["reference"].startswith("MGA-") and len(result["reference"]) == 16
    assert result["tx_hash"].startswith("0x") and result["block_number"] > 0

    # The chain really holds the hash ...
    assert chain.verify(result["reference"], result["data_hash"])["matches"] is True
    # ... and PostgreSQL holds the full record, linked to the receipt.
    receipt = OnChainZKReceipt.objects.get(tx_hash=result["tx_hash"])
    assert receipt.zk_commitment_hash == "0x" + result["data_hash"]
    assert receipt.is_verified_on_chain is True and receipt.block_number == result["block_number"]
    assert receipt.agent_execution.trigger_source == "MEDGUARD_AGENT_AUDIT"
    assert receipt.agent_execution.governorate == "Kasserine"
    assert "1320 units of Metformin from KAS-HOP-01 to KAS-PHA-01" in receipt.agent_execution.final_recommendation


def test_only_non_personal_fields_are_stored_and_hashed(world, chain):
    result = record_recommendation(world.users.admin, chain, sample_recommendation())
    stored = OnChainZKReceipt.objects.get(tx_hash=result["tx_hash"]).public_inputs_json
    assert set(stored) == {"reference", "operation"}
    assert set(stored["operation"]) == {"reference", "medication", "from_facility", "to_facility", "units", "recommended_at"}
    # Extra fields (for example a patient name) handed in by mistake are ignored, never copied.
    sneaky = sample_recommendation(patient_name="Some Patient", patient_pseudonym="a" * 64)
    result = record_recommendation(world.users.admin, chain, sneaky)
    text = str(OnChainZKReceipt.objects.get(tx_hash=result["tx_hash"]).public_inputs_json)
    assert "Some Patient" not in text and "a" * 64 not in text


def test_a_regional_auditor_records_inside_their_governorate(world, chain):
    assert record_recommendation(world.users.auditor_kas, chain, sample_recommendation())["ok"]


@pytest.mark.parametrize("user_name", ["coop_kas", "coop_sfa", "coop_nofac", "agent"])
def test_other_roles_may_not_record(world, chain, user_name):
    user = getattr(world.users, user_name)
    count = OnChainZKReceipt.objects.count()
    with pytest.raises(AuditError, match="Only a regional auditor or a national administrator"):
        record_recommendation(user, chain, sample_recommendation())
    assert OnChainZKReceipt.objects.count() == count


def test_an_auditor_cannot_record_facilities_outside_their_scope(world, chain):
    outside = sample_recommendation(from_facility="SFA-HOP-01")  # a Sfax facility, auditor is in Kasserine
    with pytest.raises(AuditError, match="outside your access scope"):
        record_recommendation(world.users.auditor_kas, chain, outside)
    assert record_recommendation(world.users.admin, chain, outside)["ok"]  # the national admin may


def test_anonymous_and_inactive_users_are_refused(world, chain):
    with pytest.raises(AuditError, match="Authentication"):
        record_recommendation(None, chain, sample_recommendation())
    world.users.admin.is_active = False
    with pytest.raises(AuditError, match="Authentication"):
        record_recommendation(world.users.admin, chain, sample_recommendation())


@pytest.mark.parametrize("changes", [
    {"units": 0}, {"units": -5}, {"units": True}, {"units": "40"}, {"units": 10**9}, {"units": None},
    {"medication": ""}, {"medication": "x" * 200}, {"medication": 7},
    {"from_facility": ""}, {"from_facility": "NOPE-01"}, {"to_facility": None},
    {"to_facility": "KAS-HOP-01"},  # same as the source
    {"recommended_at": "yesterday"}, {"recommended_at": "2026-11-20T09:30:00"}, {"recommended_at": None},
])
def test_bad_input_is_rejected_and_nothing_is_stored(world, chain, changes):
    count = AgentLoopExecution.objects.count()
    with pytest.raises(AuditError):
        record_recommendation(world.users.admin, chain, sample_recommendation(**changes))
    assert AgentLoopExecution.objects.count() == count


def test_a_missing_chain_or_a_non_dict_is_rejected(world, chain):
    with pytest.raises(AuditError, match="not configured"):
        record_recommendation(world.users.admin, None, sample_recommendation())
    with pytest.raises(AuditError, match="dictionary"):
        record_recommendation(world.users.admin, chain, "not a dict")


class BrokenChain:
    """A chain that fails like a dead node would."""

    def record(self, reference, data_hash):
        raise AuditChainError("node unreachable")


class LyingChain:
    """A chain that accepts the transaction but whose read-back does not match."""

    def record(self, reference, data_hash):
        return {"tx_hash": "0x" + "12" * 32, "block_number": 1, "contract_address": "0x0", "chain_id": 1, "network_name": "fake"}

    def verify(self, reference, data_hash):
        return {"recorded": True, "matches": False}


def test_a_failed_transaction_is_never_stored_as_recorded(world):
    with pytest.raises(AuditError, match="NOT recorded"):
        record_recommendation(world.users.admin, BrokenChain(), sample_recommendation())
    assert OnChainZKReceipt.objects.count() == 0 and AgentLoopExecution.objects.count() == 0


def test_a_hash_that_the_chain_does_not_confirm_is_never_stored_as_recorded(world):
    with pytest.raises(AuditError, match="NOT confirmed"):
        record_recommendation(world.users.admin, LyingChain(), sample_recommendation())
    assert OnChainZKReceipt.objects.count() == 0


# =============================================================================================================
# Verification and tamper detection
# =============================================================================================================
def test_an_untouched_entry_verifies(world, chain):
    reference = record_recommendation(world.users.admin, chain, sample_recommendation())["reference"]
    check = verify_recommendation(world.users.admin, chain, reference)
    assert check["verified"] is True and check["database_hash_matches"] and check["on_chain_matches"]
    assert check["operation"]["from_facility"] == "KAS-HOP-01"


def test_changing_the_database_is_detected(world, chain):
    reference = record_recommendation(world.users.admin, chain, sample_recommendation())["reference"]
    receipt = OnChainZKReceipt.objects.get(public_inputs_json__reference=reference)
    receipt.public_inputs_json["operation"]["units"] = 99999  # somebody edits the stored units
    receipt.save()

    check = verify_recommendation(world.users.admin, chain, reference)
    assert check["verified"] is False
    assert check["database_hash_matches"] is False and check["on_chain_recorded"] is True and check["on_chain_matches"] is False


def test_an_entry_that_is_only_in_the_database_is_not_verified(world, chain):
    reference = record_recommendation(world.users.admin, chain, sample_recommendation())["reference"]
    other_chain = AuditChain.local_test_chain()  # a different chain that never saw this entry
    check = verify_recommendation(world.users.admin, other_chain, reference)
    assert check["verified"] is False and check["on_chain_recorded"] is False


def test_verification_respects_the_access_scope(world, chain):
    reference = record_recommendation(world.users.admin, chain, sample_recommendation())["reference"]
    assert verify_recommendation(world.users.auditor_kas, chain, reference)["verified"]  # Kasserine entry, Kasserine auditor
    for outsider in (world.users.auditor_sfa, world.users.coop_kas):
        with pytest.raises(AuditError, match="No audit entry with that reference is visible"):
            verify_recommendation(outsider, chain, reference)


def test_unknown_and_bad_references_give_the_same_safe_message(world, chain):
    with pytest.raises(AuditError, match="No audit entry with that reference is visible"):
        verify_recommendation(world.users.admin, chain, "MGA-000000000000")
    with pytest.raises(AuditError):
        verify_recommendation(world.users.admin, chain, "")
    with pytest.raises(AuditError, match="not configured"):
        verify_recommendation(world.users.admin, None, "MGA-000000000000")
    with pytest.raises(AuditError, match="Authentication"):
        verify_recommendation(None, chain, "MGA-000000000000")
