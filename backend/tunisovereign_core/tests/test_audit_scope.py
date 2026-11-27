"""
Week 3 regression tests - WHO MAY SEE AN AUDIT ENTRY.

Rule: a regional auditor sees an audit entry only when BOTH of its facilities are inside the auditor's governorate;
the national admin and the agent service (global roles) see everything. The rule must hold in
  * verify_recommendation (and so in the LangGraph agent) and
  * the existing Week 1 REST endpoints /agent-executions/ and /zk-receipts/ (which filter on the execution's governorate).
Fixture facts: KAS-PHA-01 and KAS-HOP-01 are in Kasserine, SFA-HOP-01 is in Sfax.
"""
import pytest

from backend.tunisovereign_core.audit import (
    CROSS_GOVERNORATE_MARKER, AuditError, record_recommendation, verify_recommendation,
)
from backend.tunisovereign_core.models import AgentLoopExecution, OnChainZKReceipt
from contracts.audit_chain import AuditChain

from .conftest import client_for
from .week3_helpers import sample_recommendation

V1 = "/api/v1"
HIDDEN = "No audit entry with that reference is visible to your account."


@pytest.fixture(scope="module")
def chain():
    return AuditChain.local_test_chain()


def record_same_governorate(world, chain, units=1320):
    """Kasserine -> Kasserine."""
    return record_recommendation(world.users.admin, chain, sample_recommendation(units=units))["reference"]


def record_cross_governorate(world, chain, units=777):
    """Sfax -> Kasserine, recorded by the national admin (the only role that can see both facilities)."""
    recommendation = sample_recommendation(from_facility="SFA-HOP-01", to_facility="KAS-PHA-01", units=units)
    return record_recommendation(world.users.admin, chain, recommendation)["reference"]


def rest_results(user, endpoint):
    response = client_for(user).get(f"{V1}/{endpoint}/")
    assert response.status_code == 200
    return response.data["results"]


# =============================================================================================================
# 1. Same-scope transfer
# =============================================================================================================
def test_an_auditor_can_access_a_transfer_inside_their_governorate(world, chain):
    reference = record_same_governorate(world, chain)
    assert AgentLoopExecution.objects.get().governorate == "Kasserine"  # a real governorate: the normal Week 1 rule applies

    assert verify_recommendation(world.users.auditor_kas, chain, reference)["verified"] is True
    assert [r["public_inputs_json"]["reference"] for r in rest_results(world.users.auditor_kas, "zk-receipts")] == [reference]
    assert len(rest_results(world.users.auditor_kas, "agent-executions")) == 1
    # An auditor of another governorate gets nothing.
    assert rest_results(world.users.auditor_sfa, "zk-receipts") == []


# =============================================================================================================
# 2. Cross-governorate transfer: the DESTINATION auditor
# =============================================================================================================
def test_the_destination_auditor_cannot_see_a_cross_governorate_entry(world, chain):
    reference = record_cross_governorate(world, chain)
    assert AgentLoopExecution.objects.get().governorate == CROSS_GOVERNORATE_MARKER

    with pytest.raises(AuditError) as hidden:
        verify_recommendation(world.users.auditor_kas, chain, reference)  # Kasserine is the destination
    assert str(hidden.value) == HIDDEN

    for endpoint in ("zk-receipts", "agent-executions"):
        assert rest_results(world.users.auditor_kas, endpoint) == []


def test_nothing_about_the_hidden_entry_reaches_the_destination_auditor(world, chain):
    reference = record_cross_governorate(world, chain, units=777)
    receipt = OnChainZKReceipt.objects.get()
    client = client_for(world.users.auditor_kas)

    responses = [client.get(f"{V1}/zk-receipts/"), client.get(f"{V1}/agent-executions/"),
                 client.get(f"{V1}/zk-receipts/{receipt.pk}/"), client.get(f"{V1}/agent-executions/{receipt.agent_execution_id}/")]
    assert [r.status_code for r in responses] == [200, 200, 404, 404]
    leaked = " ".join(r.content.decode() for r in responses)
    for secret in ("SFA-HOP-01", "KAS-PHA-01", "777", reference, receipt.tx_hash, receipt.zk_commitment_hash):
        assert secret not in leaked


# =============================================================================================================
# 3. Cross-governorate transfer: the SOURCE auditor
# =============================================================================================================
def test_the_source_auditor_cannot_see_an_entry_whose_destination_is_outside_their_scope(world, chain):
    reference = record_cross_governorate(world, chain)  # Sfax -> Kasserine
    with pytest.raises(AuditError, match="not visible|No audit entry"):
        verify_recommendation(world.users.auditor_sfa, chain, reference)
    assert rest_results(world.users.auditor_sfa, "zk-receipts") == []
    assert rest_results(world.users.auditor_sfa, "agent-executions") == []


# =============================================================================================================
# 4. Global roles keep their access
# =============================================================================================================
@pytest.mark.parametrize("user_name", ["admin", "agent"])
def test_global_roles_still_see_every_entry(world, chain, user_name):
    user = getattr(world.users, user_name)
    same = record_same_governorate(world, chain)
    cross = record_cross_governorate(world, chain)

    assert verify_recommendation(user, chain, same)["verified"] is True
    assert verify_recommendation(user, chain, cross)["verified"] is True
    assert {r["public_inputs_json"]["reference"] for r in rest_results(user, "zk-receipts")} == {same, cross}
    assert len(rest_results(user, "agent-executions")) == 2


def test_coop_members_still_have_no_access_at_all(world, chain):
    record_same_governorate(world, chain)
    assert client_for(world.users.coop_kas).get(f"{V1}/zk-receipts/").status_code == 403
    with pytest.raises(AuditError, match="No audit entry"):
        verify_recommendation(world.users.coop_kas, chain, "MGA-000000000000")


# =============================================================================================================
# 5. REST uses the same rule as verification (both entries together)
# =============================================================================================================
def test_rest_and_verification_agree_for_every_role(world, chain):
    same = record_same_governorate(world, chain)
    cross = record_cross_governorate(world, chain)
    expected = {  # who may see which entry
        "auditor_kas": {same}, "auditor_sfa": set(), "admin": {same, cross}, "agent": {same, cross},
    }
    for user_name, allowed in expected.items():
        user = getattr(world.users, user_name)
        assert {r["public_inputs_json"]["reference"] for r in rest_results(user, "zk-receipts")} == allowed
        for reference in (same, cross):
            if reference in allowed:
                assert verify_recommendation(user, chain, reference)["verified"] is True
            else:
                with pytest.raises(AuditError, match=HIDDEN):
                    verify_recommendation(user, chain, reference)


# =============================================================================================================
# 6. Verification does not leak
# =============================================================================================================
def test_a_hidden_entry_looks_exactly_like_an_entry_that_does_not_exist(world, chain):
    hidden_reference = record_cross_governorate(world, chain, units=555)
    messages = []
    for reference in (hidden_reference, "MGA-FFFFFFFFFFFF"):
        with pytest.raises(AuditError) as error:
            verify_recommendation(world.users.auditor_kas, chain, reference)
        messages.append(str(error.value))
    assert messages[0] == messages[1] == HIDDEN
    for secret in ("SFA-HOP-01", "KAS-PHA-01", "555", "Metformin"):
        assert secret not in messages[0]


# =============================================================================================================
# Defence in depth: the second lock inside verify_recommendation
# =============================================================================================================
def test_verification_refuses_even_if_the_stored_governorate_is_wrong(world, chain):
    """If a cross-governorate row ever carried a real governorate (old data, manual edit), the facility check still blocks it."""
    reference = record_cross_governorate(world, chain)
    execution = AgentLoopExecution.objects.get()
    execution.governorate = "Kasserine"  # simulate a wrongly stored value: the Week 1 filter would now let the auditor in
    execution.save()
    assert len(rest_results(world.users.auditor_kas, "zk-receipts")) == 1  # (the Week 1 filter alone is fooled ...)
    with pytest.raises(AuditError, match=HIDDEN):  # ... but verification is not
        verify_recommendation(world.users.auditor_kas, chain, reference)
