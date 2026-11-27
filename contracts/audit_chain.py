"""
Web3.py service for the Week 3 audit contract (contracts/MedGuardAuditTrail.sol).

This file knows NOTHING about Django, users or medication. It only
    1) compiles the contract,  2) deploys it or attaches to a deployed copy,
    3) writes an entry (reference + hash)  4) checks an entry.
The Django side (who may record, what is hashed) lives in backend/tunisovereign_core/audit.py.

Two ways to get a blockchain, both LOCAL:
  * local_test_chain()   an in-process test chain (eth-tester). Nothing to install, used by the tests.
                         It disappears when the Python process ends.
  * from_environment()   a real local node such as Anvil, described by WEB3_RPC_URL + CONTRACT_ADDRESS
                         (+ AGENT_PRIVATE_KEY). Public networks are refused on purpose.

SECURITY: the private key is read from the environment only, it is never printed, logged or put in an error.
"""
import hashlib
import os
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

CONTRACT_FILE = Path(__file__).with_name("MedGuardAuditTrail.sol")
SOLC_VERSION = "0.8.24"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "[::1]", "host.docker.internal")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
PRIVATE_KEY_RE = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class AuditChainError(Exception):
    """Anything that went wrong with the blockchain. The message is safe to show to a user."""


# =============================================================================================================
# 1) Compile the contract
# =============================================================================================================
def _ensure_compiler() -> None:
    """Install the Solidity compiler once (it is cached in the user's home folder)."""
    import solcx

    if any(str(version) == SOLC_VERSION for version in solcx.get_installed_solc_versions()):
        return
    try:
        try:  # On company/school networks the Windows certificate store may be needed to download the compiler.
            import truststore

            truststore.inject_into_ssl()
        except ImportError:
            pass
        solcx.install_solc(SOLC_VERSION)
    except Exception as error:  # noqa: BLE001
        raise AuditChainError(
            f"The Solidity compiler {SOLC_VERSION} is not installed and could not be downloaded ({type(error).__name__}). "
            "Run once, with internet:  python -c \"import solcx; solcx.install_solc('0.8.24')\""
        ) from error


@lru_cache(maxsize=1)
def compile_contract():
    """Returns (abi, bytecode) of MedGuardAuditTrail. The result is cached for the life of the process."""
    import solcx

    _ensure_compiler()
    compiled = solcx.compile_files([str(CONTRACT_FILE)], output_values=["abi", "bin"], solc_version=SOLC_VERSION)
    contract = next(value for key, value in compiled.items() if key.endswith(":MedGuardAuditTrail"))
    return contract["abi"], contract["bin"]


# =============================================================================================================
# 2) Small helpers
# =============================================================================================================
def reference_to_bytes32(reference: str) -> bytes:
    """The contract uses a fixed-size id: the SHA-256 of the reference text (e.g. 'MGA-1A2B3C4D5E6F')."""
    if not isinstance(reference, str) or not reference.strip() or len(reference) > 64:
        raise AuditChainError("reference must be a non-empty text of at most 64 characters.")
    return hashlib.sha256(reference.encode("utf-8")).digest()


def hash_to_bytes32(data_hash: str) -> bytes:
    """data_hash is a SHA-256 written as 64 lowercase hex characters."""
    if not isinstance(data_hash, str) or not HASH_RE.match(data_hash):
        raise AuditChainError("data_hash must be 64 lowercase hexadecimal characters (a SHA-256).")
    return bytes.fromhex(data_hash)


def _check_local_url(rpc_url: str) -> None:
    """Refuse every node that is not on this machine: this project never talks to a public network."""
    parsed = urlparse(rpc_url or "")
    if parsed.scheme not in ("http", "https", "ws", "wss") or (parsed.hostname or "") not in LOCAL_HOSTS:
        raise AuditChainError("WEB3_RPC_URL must point to a node on this machine (localhost). Public networks are refused.")


# =============================================================================================================
# 3) The service
# =============================================================================================================
class AuditChain:
    """One deployed copy of the contract, plus the account used to write to it."""

    def __init__(self, web3, contract, sender: str, private_key: str = "", network_name: str = "local"):
        self.web3 = web3
        self.contract = contract
        self.sender = sender
        self._private_key = private_key  # never printed (see __repr__)
        self.network_name = network_name

    def __repr__(self) -> str:
        return f"AuditChain(network={self.network_name!r}, contract={self.contract.address!r})"

    @property
    def contract_address(self) -> str:
        return self.contract.address

    @property
    def chain_id(self) -> int:
        return int(self.web3.eth.chain_id)

    # ------------------------------------------------------------------ ways to get a chain
    @classmethod
    def local_test_chain(cls) -> "AuditChain":
        """A fresh in-process chain with the contract deployed on it. Used by the tests and for quick experiments."""
        from web3 import EthereumTesterProvider, Web3

        web3 = Web3(EthereumTesterProvider())
        return cls.deploy(web3, sender=web3.eth.accounts[0], network_name="EthereumTester-InProcess")

    @classmethod
    def deploy(cls, web3, sender: str, private_key: str = "", network_name: str = "local") -> "AuditChain":
        """Deploys a NEW copy of the contract. `sender` becomes its owner."""
        abi, bytecode = compile_contract()
        factory = web3.eth.contract(abi=abi, bytecode=bytecode)
        receipt = _send(web3, factory.constructor(), sender, private_key)
        return cls(web3, web3.eth.contract(address=receipt["contractAddress"], abi=abi), sender, private_key, network_name)

    @classmethod
    def attach(cls, web3, address: str, sender: str, private_key: str = "", network_name: str = "local") -> "AuditChain":
        """Uses a contract that is already deployed (for example the one printed by deploy_audit_contract)."""
        if not isinstance(address, str) or not ADDRESS_RE.match(address):
            raise AuditChainError("CONTRACT_ADDRESS must look like 0x followed by 40 hexadecimal characters.")
        abi, _ = compile_contract()
        if not web3.eth.get_code(web3.to_checksum_address(address)):
            raise AuditChainError("No contract exists at CONTRACT_ADDRESS on this node. Deploy it first.")
        contract = web3.eth.contract(address=web3.to_checksum_address(address), abi=abi)
        return cls(web3, contract, sender, private_key, network_name)

    @classmethod
    def connect_from_environment(cls):
        """Returns (web3, sender, private_key) for the local node described by the environment variables."""
        from web3 import Web3

        rpc_url = os.environ.get("WEB3_RPC_URL", "").strip()
        if not rpc_url:
            raise AuditChainError("WEB3_RPC_URL is not set. Start a local node (see docs) and put its URL in .env.")
        _check_local_url(rpc_url)
        web3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 10}))
        if not web3.is_connected():
            raise AuditChainError("Cannot reach the local blockchain node. Is it running?")

        private_key = os.environ.get("AGENT_PRIVATE_KEY", "").strip()
        if private_key:
            if not PRIVATE_KEY_RE.match(private_key):
                raise AuditChainError("AGENT_PRIVATE_KEY has the wrong format (expected 64 hexadecimal characters).")
            sender = web3.eth.account.from_key(private_key).address
        else:  # A local dev node (Anvil, Ganache) has unlocked accounts, so no key is needed.
            if not web3.eth.accounts:
                raise AuditChainError("The node has no unlocked account: set AGENT_PRIVATE_KEY in .env.")
            sender = web3.eth.accounts[0]
        return web3, sender, private_key

    @classmethod
    def from_environment(cls):
        """Attach to the deployed contract described by WEB3_RPC_URL + CONTRACT_ADDRESS. None when not configured."""
        if not os.environ.get("WEB3_RPC_URL", "").strip() or not os.environ.get("CONTRACT_ADDRESS", "").strip():
            return None
        web3, sender, private_key = cls.connect_from_environment()
        return cls.attach(web3, os.environ["CONTRACT_ADDRESS"].strip(), sender, private_key, f"local-chain-{web3.eth.chain_id}")

    # ------------------------------------------------------------------ write and read
    def record(self, reference: str, data_hash: str) -> dict:
        """
        Writes one entry. Returns tx details ONLY after the receipt confirms success (status 1);
        otherwise AuditChainError is raised and nothing may be reported as recorded.
        """
        reference_id = reference_to_bytes32(reference)
        hash_bytes = hash_to_bytes32(data_hash)
        receipt = _send(self.web3, self.contract.functions.recordAudit(reference_id, hash_bytes), self.sender, self._private_key)
        return {
            "tx_hash": "0x" + bytes(receipt["transactionHash"]).hex(),
            "block_number": int(receipt["blockNumber"]),
            "contract_address": self.contract.address,
            "chain_id": self.chain_id,
            "network_name": self.network_name,
        }

    def verify(self, reference: str, data_hash: str) -> dict:
        """Reads the chain (no transaction). `matches` is True only if the entry exists AND the hash is identical."""
        reference_id = reference_to_bytes32(reference)
        hash_bytes = hash_to_bytes32(data_hash)
        exists, stored_hash, recorder, recorded_at = self.contract.functions.getAudit(reference_id).call()
        return {
            "recorded": bool(exists),
            "matches": bool(exists) and stored_hash == hash_bytes,
            "on_chain_hash": stored_hash.hex() if exists else None,
            "recorded_at_unix": int(recorded_at) if exists else None,
            "recorder": recorder if exists else None,
        }


def _send(web3, function, sender: str, private_key: str) -> dict:
    """Sends one transaction, waits for the receipt and insists that it succeeded."""
    try:
        if private_key:  # sign locally; the key never leaves this process
            transaction = function.build_transaction({
                "from": sender,
                "nonce": web3.eth.get_transaction_count(sender),
                "chainId": web3.eth.chain_id,
            })
            signed = web3.eth.account.sign_transaction(transaction, private_key)
            tx_hash = web3.eth.send_raw_transaction(signed.raw_transaction)
        else:  # local dev node with an unlocked account
            tx_hash = function.transact({"from": sender})
        receipt = web3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
    except AuditChainError:
        raise
    except Exception as error:  # noqa: BLE001 - e.g. a revert with a reason, a dead node, a timeout
        raise AuditChainError(f"The blockchain transaction failed: {_safe_reason(error)}") from error
    if receipt["status"] != 1:
        raise AuditChainError("The blockchain transaction was mined but reverted. Nothing was recorded.")
    return receipt


def _safe_reason(error: Exception) -> str:
    """Short, key-free description of an error (revert reasons from our own contract are readable)."""
    text = str(error)
    for key_like in re.findall(r"[0-9a-fA-F]{64}", text):  # belt and braces: never echo a 64-hex value
        text = text.replace(key_like, "<hidden>")
    return text[:200]
