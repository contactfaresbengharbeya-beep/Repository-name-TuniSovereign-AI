"""
Week 3 - audit trail for stock-redistribution recommendations (Django side).

The blockchain part lives in contracts/audit_chain.py. This file decides WHO may record, WHAT is hashed,
and keeps the full record in PostgreSQL (the blockchain only gets a fingerprint).

Where is the record kept?  In two tables that already exist since Week 1 and were prepared for this:
    AgentLoopExecution  - what was recommended and in which conversation (visible through the existing,
                          role-scoped REST/GraphQL endpoints)
    OnChainZKReceipt    - the transaction proof.  Week 3 note: `zk_commitment_hash` holds a plain SHA-256
                          fingerprint of the operation. It is NOT a zero-knowledge proof.

What is hashed?  Only these fields: reference, medication, from_facility, to_facility, units, recommended_at.
Never a patient name, a pseudonym, a prescription or any other personal data.
"""
import hashlib
import json
import logging
import uuid

from django.db import transaction
from django.utils.dateparse import parse_datetime

from contracts.audit_chain import AuditChainError

from .constants import ROLE_NATIONAL_ADMIN, ROLE_REGIONAL_AUDITOR
from .models import AgentLoopExecution, HealthcareFacility, OnChainZKReceipt
from .scope import GLOBAL_ROLES, scoped, scoped_agent_executions

logger = logging.getLogger(__name__)

# Only supervisors record audit entries. (COOP_MEMBER cannot even read agent executions in the Week 1 rules.)
RECORDER_ROLES = (ROLE_NATIONAL_ADMIN, ROLE_REGIONAL_AUDITOR)

# WHO CAN SEE AN AUDIT ENTRY?  The Week 1 rule (scoped_agent_executions, used by the REST and GraphQL endpoints and
# by verify_recommendation below) shows an execution to a regional auditor when its `governorate` column equals the
# auditor's governorate. One column cannot describe two governorates, so:
#   * both facilities in the SAME governorate -> that governorate is stored: its auditors see the entry;
#   * facilities in DIFFERENT governorates    -> this marker is stored. It is not a real governorate, so no auditor
#     matches it and only the global roles (national admin, agent service) see the entry.
# The result: an auditor sees an entry only when BOTH facilities are inside their scope, everywhere, without
# changing any Week 1 file.
CROSS_GOVERNORATE_MARKER = "CROSS_GOVERNORATE"
TRIGGER_SOURCE = "MEDGUARD_AGENT_AUDIT"
MAX_UNITS = 1_000_000
MAX_TEXT = 80


class AuditError(Exception):
    """A problem the caller can understand. The message is safe to show."""


# =============================================================================================================
# Hashing (pure functions: easy to test)
# =============================================================================================================
def normalize_units(units) -> float:
    """40.0 and 40 must give the same hash, so whole numbers become integers."""
    value = float(units)
    return int(value) if value.is_integer() else round(value, 3)


def canonical_json(operation: dict) -> str:
    """The same data always gives the same text: sorted keys, no spaces."""
    return json.dumps(operation, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def hash_operation(operation: dict) -> str:
    """SHA-256 of the canonical text, as 64 lowercase hex characters."""
    return hashlib.sha256(canonical_json(operation).encode("utf-8")).hexdigest()


def new_reference() -> str:
    return "MGA-" + uuid.uuid4().hex[:12].upper()


# =============================================================================================================
# Validation
# =============================================================================================================
def _check_text(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_TEXT:
        raise AuditError(f"{name} must be a non-empty text of at most {MAX_TEXT} characters.")
    return value.strip()


def _check_units(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= MAX_UNITS:
        raise AuditError(f"units must be a number above 0 and at most {MAX_UNITS}.")
    return normalize_units(value)


def _check_time(value) -> str:
    parsed = parse_datetime(value) if isinstance(value, str) else None
    if parsed is None or parsed.tzinfo is None:
        raise AuditError("recommended_at must be an ISO date-time with a time zone.")
    return value


def _check_user_may_record(user) -> None:
    if user is None or not getattr(user, "is_authenticated", False) or not user.is_active:
        raise AuditError("Authentication required.")
    if user.role not in RECORDER_ROLES:
        raise AuditError("Only a regional auditor or a national administrator may record audit entries.")


def _visible_facility(user, code: str) -> HealthcareFacility:
    """The facility must exist AND be inside the caller's scope (same answer for 'missing' and 'not yours')."""
    facility = scoped(HealthcareFacility.objects.all(), user, "").filter(code=code).first()
    if facility is None:
        raise AuditError(f"Facility {code} does not exist or is outside your access scope.")
    return facility


def _both_facilities_in_scope(user, operation: dict) -> bool:
    codes = {operation.get("from_facility"), operation.get("to_facility")}
    return scoped(HealthcareFacility.objects.all(), user, "").filter(code__in=codes).count() == len(codes) == 2


# =============================================================================================================
# Record
# =============================================================================================================
def record_recommendation(user, chain, recommendation: dict, thread_id: str = "") -> dict:
    """
    Writes the fingerprint of ONE recommendation on the chain and the full record in PostgreSQL.
    Success is reported only after the blockchain receipt confirmed it and a read-back matched the hash.
    """
    _check_user_may_record(user)
    if chain is None:
        raise AuditError("The audit blockchain is not configured (set WEB3_RPC_URL and CONTRACT_ADDRESS).")
    if not isinstance(recommendation, dict):
        raise AuditError("The recommendation must be a dictionary.")

    source_code = _check_text(recommendation.get("from_facility"), "from_facility")
    destination_code = _check_text(recommendation.get("to_facility"), "to_facility")
    if source_code == destination_code:
        raise AuditError("Source and destination facility must differ.")
    source = _visible_facility(user, source_code)
    destination = _visible_facility(user, destination_code)
    # See CROSS_GOVERNORATE_MARKER: who may later read this entry depends on this value.
    visibility_governorate = destination.governorate if source.governorate == destination.governorate else CROSS_GOVERNORATE_MARKER

    reference = new_reference()
    operation = {
        "reference": reference,
        "medication": _check_text(recommendation.get("medication"), "medication"),
        "from_facility": source_code,
        "to_facility": destination_code,
        "units": _check_units(recommendation.get("units")),
        "recommended_at": _check_time(recommendation.get("recommended_at")),
    }
    data_hash = hash_operation(operation)

    try:
        receipt = chain.record(reference, data_hash)
        read_back = chain.verify(reference, data_hash)
    except AuditChainError as error:
        raise AuditError(f"NOT recorded on the blockchain. {error}") from error
    if not read_back["matches"]:
        raise AuditError("NOT confirmed: the blockchain read-back did not match the hash.")

    try:
        with transaction.atomic():
            execution = AgentLoopExecution.objects.create(
                thread_id=thread_id[:64],
                governorate=visibility_governorate,
                trigger_source=TRIGGER_SOURCE,
                parsed_intent_json={"intent": "RECORD_AUDIT", "recorded_by_role": user.role},
                mcp_tools_invoked=["recommend_stock_redistribution"],
                skills_executed=[],
                final_recommendation=(
                    f"Send {operation['units']} units of {operation['medication']} "
                    f"from {source_code} to {destination_code}."
                ),
                confidence_score=0.0,  # required column; not used: the recommendation is rule-based, not a probability
            )
            OnChainZKReceipt.objects.create(
                agent_execution=execution,
                zk_commitment_hash="0x" + data_hash,
                public_inputs_json={"reference": reference, "operation": operation},
                tx_hash=receipt["tx_hash"],
                block_number=receipt["block_number"],
                network_name=receipt["network_name"][:32],
                is_verified_on_chain=True,  # we just read the entry back from the chain and the hash matched
            )
    except Exception:
        # The chain already holds the entry, the database does not: say so instead of hiding it.
        logger.exception("Audit entry %s is on the chain but the database save failed", reference)
        raise AuditError(
            f"The entry {reference} was recorded on the blockchain but saving it in the database failed. "
            "Contact the maintainers with this reference."
        )

    return {"ok": True, "reference": reference, "data_hash": data_hash, **receipt}


# =============================================================================================================
# Verify
# =============================================================================================================
def verify_recommendation(user, chain, reference: str) -> dict:
    """
    Re-computes the hash from the data stored in PostgreSQL and asks the chain whether it holds that same hash.
    A changed database row makes `on_chain_matches` False.
    """
    if user is None or not getattr(user, "is_authenticated", False) or not user.is_active:
        raise AuditError("Authentication required.")
    if chain is None:
        raise AuditError("The audit blockchain is not configured (set WEB3_RPC_URL and CONTRACT_ADDRESS).")
    reference = _check_text(reference, "reference")

    allowed = scoped_agent_executions(AgentLoopExecution.objects.all(), user)
    receipt = (
        OnChainZKReceipt.objects.filter(agent_execution__in=allowed, public_inputs_json__reference=reference)
        .select_related("agent_execution").first()
    )
    if receipt is None:  # same message for "does not exist" and "not visible to you"
        raise AuditError("No audit entry with that reference is visible to your account.")

    operation = receipt.public_inputs_json["operation"]
    if user.role not in GLOBAL_ROLES and not _both_facilities_in_scope(user, operation):
        # Second lock (the first is the governorate filter above): never show an entry to someone who cannot see
        # BOTH of its facilities. Same message as "not found", so nothing is revealed.
        raise AuditError("No audit entry with that reference is visible to your account.")
    recomputed_hash = hash_operation(operation)
    stored_hash_matches = receipt.zk_commitment_hash == "0x" + recomputed_hash
    try:
        on_chain = chain.verify(reference, recomputed_hash)
    except AuditChainError as error:
        raise AuditError(f"Could not read the blockchain: {error}") from error

    return {
        "ok": True,
        "reference": reference,
        "operation": operation,
        "database_hash_matches": stored_hash_matches,
        "on_chain_recorded": on_chain["recorded"],
        "on_chain_matches": on_chain["matches"],
        "verified": stored_hash_matches and on_chain["matches"],
        "tx_hash": receipt.tx_hash,
        "block_number": receipt.block_number,
    }
