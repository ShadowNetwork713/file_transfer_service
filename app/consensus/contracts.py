from __future__ import annotations

import types
from dataclasses import dataclass, fields
from enum import StrEnum
from typing import Any, Protocol, Self, Union, get_args, get_origin, get_type_hints

from app.core.block import Block
from app.core.record import Record

NETWORK_ID = "fts-v2"
PROTOCOL_VERSION = 2
LEADER_ID = "A"
NODE_IDS = ("A", "B", "C")
MAX_RECORDS_PER_BLOCK = 100
MAX_PROPOSAL_BYTES = 64 * 1024
MIN_PEER_BODY_BYTES = 256 * 1024


class ErrorCode(StrEnum):
    BAD_FORMAT = "BAD_FORMAT"
    NETWORK_MISMATCH = "NETWORK_MISMATCH"
    HASH_MISMATCH = "HASH_MISMATCH"
    INVALID_SIGNATURE = "INVALID_SIGNATURE"
    UNKNOWN_NODE = "UNKNOWN_NODE"
    NOT_LEADER = "NOT_LEADER"
    RECORD_CONFLICT = "RECORD_CONFLICT"
    BLOCK_CONFLICT = "BLOCK_CONFLICT"
    PROPOSAL_CONFLICT = "PROPOSAL_CONFLICT"
    VOTE_CONFLICT = "VOTE_CONFLICT"
    INDEX_MISMATCH = "INDEX_MISMATCH"
    PREV_HASH_MISMATCH = "PREV_HASH_MISMATCH"
    INVALID_CERTIFICATE = "INVALID_CERTIFICATE"
    CHAIN_INVALID = "CHAIN_INVALID"
    STORAGE_ERROR = "STORAGE_ERROR"
    CONFIGURATION_ERROR = "CONFIGURATION_ERROR"


class ConsensusError(Exception):
    def __init__(self, code: ErrorCode, message: str, *, verified_conflict: bool = False):
        self.verified_conflict = verified_conflict
        self.code = code
        self.message = message
        super().__init__(message)

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code.value, "message": self.message}


class RegistrationStatus(StrEnum):
    PENDING = "PENDING"
    PROPOSED = "PROPOSED"
    CONFIRMING = "CONFIRMING"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"


class ProofStatus(StrEnum):
    VALID = "VALID"
    INVALID = "INVALID"
    NOT_FOUND = "NOT_FOUND"
    NOT_CONFIRMED = "NOT_CONFIRMED"
    CHAIN_INVALID = "CHAIN_INVALID"


class CommitStatus(StrEnum):
    COMMITTED = "COMMITTED"
    ALREADY_COMMITTED = "ALREADY_COMMITTED"


class VoteStatus(StrEnum):
    WAITING = "WAITING"
    QUORUM_READY = "QUORUM_READY"
    COMMITTED = "COMMITTED"


def _camel(name: str) -> str:
    first, *rest = name.split("_")
    return first + "".join(word.title() for word in rest)


def _encode(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, (tuple, list)):
        return [_encode(item) for item in value]
    return value


def _decode(kind: Any, value: Any) -> Any:
    origin = get_origin(kind)
    if origin in (Union, types.UnionType):
        for option in get_args(kind):
            try:
                return _decode(option, value)
            except (ValueError, TypeError, KeyError, ConsensusError):
                continue
        raise ValueError("Value does not match the declared union")
    if kind is type(None):
        if value is not None:
            raise ValueError("Expected null")
        return None
    if origin is tuple:
        if not isinstance(value, list):
            raise ValueError("Expected JSON array")
        return tuple(_decode(get_args(kind)[0], item) for item in value)
    if kind in (Block, Record):
        # Reuse strict format and core hash checks for nested core objects.
        from app.consensus.validation import parse_block, parse_record

        return parse_block(value) if kind is Block else parse_record(value)
    if isinstance(kind, type) and issubclass(kind, Wire):
        return kind.from_dict(value)
    if isinstance(kind, type) and issubclass(kind, StrEnum):
        return kind(value)
    if type(value) is not kind:
        raise ValueError(f"Expected {kind.__name__}")
    return value


class Wire:
    def to_dict(self) -> dict[str, Any]:
        return {_camel(f.name): _encode(getattr(self, f.name)) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        try:
            if type(data) is not dict or set(data) != {_camel(f.name) for f in fields(cls)}:
                raise ValueError(f"Expected exactly the fields of {cls.__name__}")
            hints = get_type_hints(cls)
            return cls(**{
                f.name: _decode(hints[f.name], data[_camel(f.name)])
                for f in fields(cls)
            })
        except (ValueError, TypeError, KeyError) as error:
            raise ConsensusError(ErrorCode.BAD_FORMAT, str(error)) from error


@dataclass(frozen=True)
class Vote(Wire):
    network_id: str
    protocol_version: int
    proposal_id: str
    height: int
    block_hash: str
    node_id: str
    decision: str
    signature: str

    def signing_payload(self) -> dict[str, Any]:
        return {key: value for key, value in self.to_dict().items() if key != "signature"}


@dataclass(frozen=True)
class Certificate(Wire):
    proposal_id: str
    network_id: str
    protocol_version: int
    height: int
    block_hash: str
    votes: tuple[Vote, ...]


@dataclass(frozen=True)
class Proposal(Wire):
    network_id: str
    protocol_version: int
    leader_id: str
    proposal_id: str
    height: int
    block: Block
    leader_vote: Vote


@dataclass(frozen=True)
class RegistrationResult(Wire):
    record: Record
    status: RegistrationStatus
    proposal_id: str | None = None
    block_index: int | None = None
    block_hash: str | None = None


@dataclass(frozen=True)
class CommittedBlock(Wire):
    block: Block
    certificate: Certificate | None


@dataclass(frozen=True)
class CommitResult(Wire):
    status: CommitStatus
    committed: CommittedBlock


@dataclass(frozen=True)
class VoteResult(Wire):
    status: VoteStatus
    votes: tuple[Vote, ...]
    certificate: Certificate | None = None
    committed: CommittedBlock | None = None


@dataclass(frozen=True)
class ValidationIssue(Wire):
    code: str
    message: str
    block_index: int | None = None


@dataclass(frozen=True)
class ValidationResult(Wire):
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def is_valid(self) -> bool:
        return not self.issues


@dataclass(frozen=True)
class NodeStatus(Wire):
    node_id: str
    network_id: str
    protocol_version: int
    leader_id: str
    height: int | None
    genesis_hash: str | None
    tip_hash: str | None
    chain_valid: bool
    validation: ValidationResult
    current_proposal: Proposal | None
    pending_records: tuple[RegistrationResult, ...]
    votes: tuple[Vote, ...]


@dataclass(frozen=True)
class RecordProof(Wire):
    status: ProofStatus
    validation: ValidationResult
    record: Record | None = None
    block_index: int | None = None
    block_hash: str | None = None
    block: Block | None = None
    certificate: Certificate | None = None
    registration_status: RegistrationStatus | None = None


class ConsensusServiceProtocol(Protocol):
    def submit_record(self, record: Record | dict[str, Any]) -> RegistrationResult: ...
    def get_status(self) -> NodeStatus: ...
    def get_committed_block(self, index: int) -> CommittedBlock | None: ...
    def verify_committed_block(self, block: Block | dict[str, Any],
                               certificate: Certificate | dict[str, Any] | None) -> CommittedBlock: ...
    def propose_pending(self) -> Proposal | None: ...
    def accept_proposal(self, proposal: Proposal | dict[str, Any]) -> Vote: ...
    def accept_vote(self, vote: Vote | dict[str, Any], *, commit: bool = True) -> VoteResult: ...
    def accept_commit(self, block: Block | dict[str, Any], certificate: Certificate | dict[str, Any]) -> CommitResult: ...
    def validate_chain(self) -> ValidationResult: ...
    def find_committed_record(self, document_id: str, record_hash: str) -> RecordProof: ...
