// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/// @title MedGuardAuditTrail
/// @notice Educational audit trail for Tunihara-MedGuard stock-redistribution recommendations.
///
/// What is stored on the blockchain?  ONLY a fingerprint:
///   * referenceId : an id for the recommendation (the SHA-256 of a text such as "MGA-1A2B3C4D5E6F")
///   * dataHash    : the SHA-256 of the recommendation data (medication, facilities, units, time)
/// The real data stays in PostgreSQL. If somebody later changes the data in the database, its hash no longer
/// matches the hash written here, so the change is detected. The chain does NOT replace the database.
///
/// No patient name, medical record or other personal data may ever be sent to this contract.
/// Local / test networks only: this contract was never meant for a public network or for real money.
contract MedGuardAuditTrail {
    struct AuditEntry {
        bytes32 dataHash;
        address recorder;
        uint256 recordedAt;
        bool exists;
    }

    /// The account that deployed the contract. Only this account can write entries; everybody can read them.
    address public immutable owner;

    /// Number of entries recorded so far.
    uint256 public entryCount;

    mapping(bytes32 => AuditEntry) private entries;

    event AuditRecorded(bytes32 indexed referenceId, bytes32 dataHash, address indexed recorder, uint256 recordedAt);

    constructor() {
        owner = msg.sender;
    }

    /// Writes one entry. An entry can never be changed or deleted, and a reference can be used only once.
    function recordAudit(bytes32 referenceId, bytes32 dataHash) external {
        require(msg.sender == owner, "only the owner can record");
        require(referenceId != bytes32(0), "reference must not be empty");
        require(dataHash != bytes32(0), "hash must not be empty");
        require(!entries[referenceId].exists, "reference already recorded");

        entries[referenceId] = AuditEntry(dataHash, msg.sender, block.timestamp, true);
        entryCount += 1;
        emit AuditRecorded(referenceId, dataHash, msg.sender, block.timestamp);
    }

    /// Reads one entry. `exists` is false when the reference was never recorded.
    function getAudit(bytes32 referenceId)
        external
        view
        returns (bool exists, bytes32 dataHash, address recorder, uint256 recordedAt)
    {
        AuditEntry storage entry = entries[referenceId];
        return (entry.exists, entry.dataHash, entry.recorder, entry.recordedAt);
    }

    /// True only when the reference exists AND its stored hash equals `dataHash`.
    function verifyAudit(bytes32 referenceId, bytes32 dataHash) external view returns (bool) {
        AuditEntry storage entry = entries[referenceId];
        return entry.exists && entry.dataHash == dataHash;
    }
}
