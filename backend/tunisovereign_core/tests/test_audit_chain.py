"""
Week 3 tests - the Solidity contract and the Web3.py service (contracts/audit_chain.py).
They run on an in-process test chain: no network, no real money, nothing to install besides the Python packages.
"""
import hashlib

import pytest

from contracts.audit_chain import AuditChain, AuditChainError, _safe_reason, hash_to_bytes32, reference_to_bytes32

HASH_A = hashlib.sha256(b"operation A").hexdigest()
HASH_B = hashlib.sha256(b"operation B").hexdigest()


@pytest.fixture(scope="module")
def chain():
    return AuditChain.local_test_chain()


# =============================================================================================================
# The contract, through the service
# =============================================================================================================
def test_an_entry_can_be_recorded_and_verified(chain):
    receipt = chain.record("MGA-TEST00000001", HASH_A)
    assert receipt["tx_hash"].startswith("0x") and len(receipt["tx_hash"]) == 66
    assert receipt["block_number"] > 0 and receipt["contract_address"] == chain.contract_address

    check = chain.verify("MGA-TEST00000001", HASH_A)
    assert check["recorded"] is True and check["matches"] is True
    assert check["on_chain_hash"] == HASH_A and check["recorded_at_unix"] > 0


def test_a_different_hash_does_not_match(chain):
    chain.record("MGA-TEST00000002", HASH_A)
    check = chain.verify("MGA-TEST00000002", HASH_B)
    assert check["recorded"] is True and check["matches"] is False


def test_an_unknown_reference_is_reported_as_not_recorded(chain):
    check = chain.verify("MGA-NEVER0000000", HASH_A)
    assert check == {"recorded": False, "matches": False, "on_chain_hash": None, "recorded_at_unix": None, "recorder": None}


def test_a_reference_can_only_be_recorded_once(chain):
    chain.record("MGA-TEST00000003", HASH_A)
    with pytest.raises(AuditChainError, match="already recorded"):
        chain.record("MGA-TEST00000003", HASH_B)
    assert chain.verify("MGA-TEST00000003", HASH_A)["matches"] is True  # the first entry is untouched


def test_only_the_owner_can_write(chain):
    stranger = AuditChain(chain.web3, chain.contract, chain.web3.eth.accounts[1])
    with pytest.raises(AuditChainError, match="only the owner"):
        stranger.record("MGA-TEST00000004", HASH_A)
    assert chain.verify("MGA-TEST00000004", HASH_A)["recorded"] is False


def test_an_all_zero_hash_is_refused_by_the_contract(chain):
    with pytest.raises(AuditChainError, match="hash must not be empty"):
        chain.record("MGA-TEST00000005", "0" * 64)


def test_the_entry_counter_and_the_event(chain):
    before = chain.contract.functions.entryCount().call()
    chain.record("MGA-TEST00000006", HASH_A)
    assert chain.contract.functions.entryCount().call() == before + 1
    events = chain.contract.events.AuditRecorded().get_logs(from_block=0)
    assert reference_to_bytes32("MGA-TEST00000006") in [event["args"]["referenceId"] for event in events]


def test_signing_with_a_private_key_works_too(chain):
    """The path used with a real local node (Anvil): the transaction is signed in Python, not by the node."""
    web3 = chain.web3
    key = web3.provider.ethereum_tester.backend.account_keys[0].to_hex()
    keyed = AuditChain(web3, chain.contract, web3.eth.accounts[0], private_key=key)
    assert keyed.record("MGA-TEST00000007", HASH_A)["block_number"] > 0
    assert chain.verify("MGA-TEST00000007", HASH_A)["matches"] is True


# =============================================================================================================
# Input validation
# =============================================================================================================
@pytest.mark.parametrize("bad_hash", ["", "abc", "G" * 64, "A" * 64, HASH_A + "0", None, 123, "0x" + HASH_A])
def test_bad_hashes_are_rejected_before_any_transaction(chain, bad_hash):
    with pytest.raises(AuditChainError):
        chain.record("MGA-TEST00000008", bad_hash)
    with pytest.raises(AuditChainError):
        hash_to_bytes32(bad_hash)


@pytest.mark.parametrize("bad_reference", ["", "   ", "x" * 65, None, 5])
def test_bad_references_are_rejected(chain, bad_reference):
    with pytest.raises(AuditChainError):
        chain.record(bad_reference, HASH_A)
    with pytest.raises(AuditChainError):
        reference_to_bytes32(bad_reference)


def test_the_reference_id_is_the_sha256_of_the_text():
    assert reference_to_bytes32("MGA-ABC") == hashlib.sha256(b"MGA-ABC").digest()


# =============================================================================================================
# Local-only and secrets
# =============================================================================================================
@pytest.mark.parametrize("url", [
    "https://mainnet.infura.io/v3/abc", "http://example.com:8545", "http://192.168.1.20:8545", "ftp://localhost", "localhost:8545", "",
])
def test_non_local_nodes_are_refused(monkeypatch, url):
    monkeypatch.setenv("WEB3_RPC_URL", url)
    with pytest.raises(AuditChainError):
        AuditChain.connect_from_environment()


def test_from_environment_returns_none_when_the_chain_is_not_configured(monkeypatch):
    monkeypatch.delenv("WEB3_RPC_URL", raising=False)
    monkeypatch.delenv("CONTRACT_ADDRESS", raising=False)
    assert AuditChain.from_environment() is None
    monkeypatch.setenv("WEB3_RPC_URL", "http://127.0.0.1:8545")
    assert AuditChain.from_environment() is None  # still no contract address


def test_a_dead_local_node_gives_a_clear_error(monkeypatch):
    monkeypatch.setenv("WEB3_RPC_URL", "http://127.0.0.1:1")  # nothing listens on port 1
    with pytest.raises(AuditChainError, match="Cannot reach"):
        AuditChain.connect_from_environment()


def test_attach_refuses_a_bad_or_empty_address(chain):
    with pytest.raises(AuditChainError):
        AuditChain.attach(chain.web3, "not-an-address", chain.sender)
    with pytest.raises(AuditChainError, match="No contract"):
        AuditChain.attach(chain.web3, "0x" + "11" * 20, chain.sender)


def test_the_private_key_never_appears_in_text_or_errors(chain):
    secret = "ab" * 32
    keyed = AuditChain(chain.web3, chain.contract, chain.sender, private_key=secret)
    assert secret not in repr(keyed) and secret not in str(keyed)
    assert secret not in _safe_reason(RuntimeError(f"boom {secret} boom"))


def test_a_reverted_transaction_is_never_reported_as_recorded(chain):
    """record() raises instead of returning details: the caller cannot claim success."""
    with pytest.raises(AuditChainError):
        chain.record("MGA-TEST00000009", HASH_A)
        chain.record("MGA-TEST00000009", HASH_A)
