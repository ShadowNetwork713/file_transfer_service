from typing import Any
from uuid import UUID

from app.consensus.contracts import LEADER_ID, NETWORK_ID, PROTOCOL_VERSION, Certificate, ConsensusError, ErrorCode, Proposal, Vote
from app.core.block import Block
from app.core.hashing import Blake2bHashService, is_valid_hash
from app.core.record import Record

HASHING = Blake2bHashService()


def require(condition: bool, code: ErrorCode, message: str) -> None:
    if not condition:
        raise ConsensusError(code, message)


def uint(value: Any, field: str) -> None:
    require(type(value) is int and 0 <= value <= 2**63 - 1,
            ErrorCode.BAD_FORMAT, f"{field} must be an unsigned SQLite int64")


def uuid(value: Any, field: str) -> None:
    try:
        valid = type(value) is str and str(UUID(value)) == value
    except ValueError:
        valid = False
    require(valid, ErrorCode.BAD_FORMAT, f"{field} must be a canonical UUID")


def exact(data: Any, keys: set[str], name: str) -> dict[str, Any]:
    require(type(data) is dict and set(data) == keys,
            ErrorCode.BAD_FORMAT, f"Invalid fields in {name}")
    return data


def wire_data(value: Any, kind: type) -> Any:
    try:
        return value.to_dict() if isinstance(value, kind) else value
    except (AttributeError, TypeError, ValueError) as error:
        raise ConsensusError(ErrorCode.BAD_FORMAT, f"Malformed {kind.__name__}") from error


def parse_record(value: Record | dict[str, Any]) -> Record:
    data = wire_data(value, Record)
    exact(data, {"recordId", "documentId", "fileHash", "timestamp", "recordHash"}, "Record")
    uuid(data["recordId"], "recordId")
    uuid(data["documentId"], "documentId")
    uint(data["timestamp"], "timestamp")
    require(is_valid_hash(data["fileHash"]) and is_valid_hash(data["recordHash"]),
            ErrorCode.BAD_FORMAT, "Record hashes must be lowercase hex of length 64")
    record = Record.from_dict(data)
    require(record.verify(HASHING), ErrorCode.HASH_MISMATCH, "recordHash mismatch")
    return record


def parse_block(value: Block | dict[str, Any]) -> Block:
    data = wire_data(value, Block)
    exact(data, {"index", "timestamp", "prevHash", "records", "hash"}, "Block")
    uint(data["index"], "index")
    uint(data["timestamp"], "timestamp")
    require(is_valid_hash(data["prevHash"]) and is_valid_hash(data["hash"]),
            ErrorCode.BAD_FORMAT, "Block hashes must be lowercase hex of length 64")
    require(type(data["records"]) is list, ErrorCode.BAD_FORMAT, "records must be an array")
    records = [parse_record(item) for item in data["records"]]
    require(data["index"] == 0 or bool(records), ErrorCode.BAD_FORMAT, "Empty non-genesis block")
    require(len({r.record_id for r in records}) == len(records)
            and len({r.record_hash for r in records}) == len(records),
            ErrorCode.RECORD_CONFLICT, "Duplicate record in block")
    block = Block(data["index"], data["timestamp"], data["prevHash"], records, data["hash"])
    require(block.verify(HASHING), ErrorCode.HASH_MISMATCH, "Block hash mismatch")
    return block


def network(network_id: str, protocol_version: int) -> None:
    require(network_id == NETWORK_ID and type(protocol_version) is int
            and protocol_version == PROTOCOL_VERSION,
            ErrorCode.NETWORK_MISMATCH, "Expected network fts-v2, protocolVersion 2")


def parse_vote(value: Vote | dict[str, Any]) -> Vote:
    vote = Vote.from_dict(wire_data(value, Vote))
    network(vote.network_id, vote.protocol_version)
    uuid(vote.proposal_id, "proposalId")
    uint(vote.height, "height")
    require(vote.height > 0 and is_valid_hash(vote.block_hash)
            and vote.decision == "APPROVE", ErrorCode.BAD_FORMAT, "Invalid vote payload")
    require(len(vote.signature) == 128 and all(c in "0123456789abcdef" for c in vote.signature),
            ErrorCode.BAD_FORMAT, "Expected lowercase Ed25519 signature hex")
    return vote


def parse_certificate(value: Certificate | dict[str, Any]) -> Certificate:
    cert = Certificate.from_dict(wire_data(value, Certificate))
    network(cert.network_id, cert.protocol_version)
    uuid(cert.proposal_id, "proposalId")
    uint(cert.height, "height")
    require(cert.height > 0 and is_valid_hash(cert.block_hash),
            ErrorCode.BAD_FORMAT, "Invalid certificate header")
    return cert


def parse_proposal(value: Proposal | dict[str, Any]) -> Proposal:
    proposal = Proposal.from_dict(wire_data(value, Proposal))
    network(proposal.network_id, proposal.protocol_version)
    uuid(proposal.proposal_id, "proposalId")
    uint(proposal.height, "height")
    require(proposal.leader_id == LEADER_ID, ErrorCode.NOT_LEADER, "Proposal must originate at A")
    require(proposal.height == proposal.block.index and proposal.height > 0,
            ErrorCode.INDEX_MISMATCH, "Proposal height differs from block index")
    return proposal
