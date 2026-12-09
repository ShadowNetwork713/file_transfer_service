from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from app.chain_store.sqlite import SQLiteChainStore, dump, load
from app.consensus.contracts import LEADER_ID, NETWORK_ID, PROTOCOL_VERSION, MAX_RECORDS_PER_BLOCK, MAX_PROPOSAL_BYTES, MIN_PEER_BODY_BYTES, NODE_IDS, Certificate, CommitResult, CommitStatus, CommittedBlock, ConsensusError, ErrorCode, NodeStatus, ProofStatus, Proposal, RecordProof, RegistrationResult, RegistrationStatus, ValidationResult, Vote, VoteResult, VoteStatus
from app.consensus.crypto import NodeSigner
from app.consensus.storage_validation import validate_storage
from app.consensus.validation import HASHING, parse_block, parse_proposal, parse_record, require, uint, uuid
from app.core.block import Block
from app.core.blockchain import Blockchain
from app.core.hashing import is_valid_hash
from app.core.record import Record


@dataclass(frozen=True)
class NodeConfig:
    node_id: str
    sqlite_path: str | Path
    network_id: str = NETWORK_ID
    protocol_version: int = PROTOCOL_VERSION
    leader_id: str = LEADER_ID


class ConsensusService:
    def __init__(self, config: NodeConfig, private_key: bytes | Ed25519PrivateKey,
                 trusted_public_keys: Mapping[str, bytes | Ed25519PublicKey]):
        require(config.network_id == NETWORK_ID
                and type(config.protocol_version) is int
                and config.protocol_version == PROTOCOL_VERSION
                and config.leader_id == LEADER_ID,
                ErrorCode.CONFIGURATION_ERROR, "Only fts-v2 / protocol 2 / leader A is supported")
        self.config = config
        self._signer = NodeSigner(config.node_id, private_key, trusted_public_keys)
        self._genesis = Blockchain(HASHING).create_genesis()
        self._metadata = {
            "networkId": NETWORK_ID, "protocolVersion": PROTOCOL_VERSION,
            "leaderId": LEADER_ID, "nodeId": config.node_id,
            "genesisHash": self._genesis.hash,
            "trustedPublicKeys": self._signer.public_hex,
        }
        self._blocked: ValidationResult | None = None
        self._store = SQLiteChainStore(config.sqlite_path, self._metadata, self._genesis)
        try:
            self.validate_chain()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._store.close()

    def __enter__(self) -> ConsensusService:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _proposal(self, db: sqlite3.Connection, height: int) -> Proposal | None:
        row = db.execute("SELECT payload FROM proposals WHERE height=?", (height,)).fetchone()
        return parse_proposal(load(row[0])) if row else None

    def _votes(self, db: sqlite3.Connection, height: int) -> tuple[Vote, ...]:
        return tuple(self._signer.verify(load(row[0])) for row in db.execute(
            "SELECT payload FROM votes WHERE height=? ORDER BY node_id", (height,)))

    def _committed(self, db: sqlite3.Connection, height: int) -> CommittedBlock | None:
        row = db.execute("SELECT payload FROM blocks WHERE height=?", (height,)).fetchone()
        if not row:
            return None
        block = parse_block(load(row[0]))
        cert = db.execute("SELECT payload FROM certificates WHERE height=?", (height,)).fetchone()
        return CommittedBlock(block, self._signer.certificate(load(cert[0]), block) if cert else None)

    @staticmethod
    def _tip(db: sqlite3.Connection) -> sqlite3.Row:
        return db.execute("SELECT * FROM blocks ORDER BY height DESC LIMIT 1").fetchone()

    def _validate(self, db: sqlite3.Connection) -> ValidationResult:
        report = validate_storage(db, expected_metadata=self._metadata,
                                  genesis=self._genesis, signer=self._signer,
                                  node_id=self.config.node_id)
        if not report.is_valid:
            self._blocked = report
        return self._blocked or report

    def _guard(self, db: sqlite3.Connection) -> None:
        report = self._validate(db)
        require(report.is_valid, ErrorCode.CHAIN_INVALID,
                report.issues[0].message if report.issues else "Invalid local chain")

    def validate_chain(self) -> ValidationResult:
        with self._store.transaction() as db:
            return self._validate(db)

    @staticmethod
    def _record_row(db: sqlite3.Connection, record: Record) -> sqlite3.Row | None:
        rows = db.execute("SELECT * FROM registrations WHERE record_hash=? OR record_id=?",
                          (record.record_hash, record.record_id)).fetchall()
        require(all(load(row["payload"]) == record.to_dict() for row in rows),
                ErrorCode.RECORD_CONFLICT, "Record identifier already belongs to different data")
        return rows[0] if rows else None

    def _register(self, db: sqlite3.Connection, record: Record) -> sqlite3.Row:
        row = self._record_row(db, record)
        if row is None:
            db.execute("""INSERT INTO registrations
                (record_hash,record_id,document_id,payload,status) VALUES(?,?,?,?,?)""",
                (record.record_hash, record.record_id, record.document_id, dump(record), RegistrationStatus.PENDING))
            row = self._record_row(db, record)
        return row

    def _registration(self, db: sqlite3.Connection, row: sqlite3.Row) -> RegistrationResult:
        block_hash = None
        if row["block_height"] is not None:
            block_hash = db.execute("SELECT block_hash FROM blocks WHERE height=?", (row["block_height"],)).fetchone()[0]
        return RegistrationResult(parse_record(load(row["payload"])), RegistrationStatus(row["status"]),
                                  row["proposal_id"], row["block_height"], block_hash)

    def submit_record(self, record: Record | dict[str, Any]) -> RegistrationResult:
        record = parse_record(record)
        with self._store.transaction() as db:
            self._guard(db)
            return self._registration(db, self._register(db, record))

    def _check_extension(self, db: sqlite3.Connection, block: Block) -> None:
        tip = self._tip(db)
        require(block.index == tip["height"] + 1, ErrorCode.INDEX_MISMATCH, "Expected next committed height")
        require(block.prev_hash == tip["block_hash"], ErrorCode.PREV_HASH_MISMATCH, "Block does not extend local tip")
        for record in block.records:
            row = self._record_row(db, record)
            require(row is None or row["status"] != RegistrationStatus.CONFIRMED,
                    ErrorCode.RECORD_CONFLICT, "Record is already committed")

    def _save_vote(self, db: sqlite3.Connection, vote: Vote) -> None:
        row = db.execute("SELECT payload FROM votes WHERE height=? AND node_id=?", (vote.height, vote.node_id)).fetchone()
        if row:
            require(load(row[0]) == vote.to_dict(), ErrorCode.VOTE_CONFLICT, "Node already voted at this height")
        else:
            db.execute("INSERT INTO votes(height,node_id,payload) VALUES(?,?,?)", (vote.height, vote.node_id, dump(vote)))

    def _save_proposal(self, db: sqlite3.Connection, p: Proposal, own_vote: Vote,
                       status: RegistrationStatus) -> None:
        db.execute("INSERT INTO proposals(height,proposal_id,payload,state) VALUES(?,?,?,'ACTIVE')",
                   (p.height, p.proposal_id, dump(p)))
        self._save_vote(db, p.leader_vote)
        self._save_vote(db, own_vote)
        db.execute("INSERT INTO vote_locks(height,proposal_id,block_hash,node_id) VALUES(?,?,?,?)",
                   (p.height, p.proposal_id, p.block.hash, self.config.node_id))
        for record in p.block.records:
            self._register(db, record)
            db.execute("UPDATE registrations SET status=?,proposal_id=? WHERE record_hash=?",
                       (status, p.proposal_id, record.record_hash))

    @staticmethod
    def _fits_peer_messages(proposal_id: str, block: Block) -> bool:
        # Size-only placeholders, never signed, stored or sent.
        votes = tuple(Vote(NETWORK_ID, PROTOCOL_VERSION, proposal_id, block.index,
                           block.hash, node, "APPROVE", "0" * 128) for node in NODE_IDS)
        proposal = Proposal(NETWORK_ID, PROTOCOL_VERSION, LEADER_ID, proposal_id,
                            block.index, block, votes[0])
        certificate = Certificate(proposal_id, NETWORK_ID, PROTOCOL_VERSION,
                                  block.index, block.hash, votes)
        committed = CommittedBlock(block, certificate)
        response = CommitResult(CommitStatus.ALREADY_COMMITTED, committed)
        return (len(dump(proposal).encode("utf-8")) <= MAX_PROPOSAL_BYTES
                and len(dump(committed).encode("utf-8")) <= MIN_PEER_BODY_BYTES
                and len(dump(response).encode("utf-8")) <= MIN_PEER_BODY_BYTES)

    def propose_pending(self) -> Proposal | None:
        require(self.config.node_id == LEADER_ID, ErrorCode.NOT_LEADER, "Only A can propose")
        with self._store.transaction() as db:
            self._guard(db)
            tip = self._tip(db)
            existing = self._proposal(db, tip["height"] + 1)
            if existing:
                return existing
            records = [parse_record(load(row[0])) for row in db.execute(
                "SELECT payload FROM registrations WHERE status='PENDING' ORDER BY rowid LIMIT ?",
                (MAX_RECORDS_PER_BLOCK,))]
            if not records:
                return None
            pid = str(uuid4())
            while records:
                block = Block.create(tip["height"] + 1, tip["block_hash"], records, HASHING)
                if self._fits_peer_messages(pid, block):
                    break
                records.pop()
            require(bool(records), ErrorCode.CONFIGURATION_ERROR,
                    "A single pending record exceeds the consensus message budget")
            vote = self._signer.sign(pid, block)
            proposal = Proposal(NETWORK_ID, PROTOCOL_VERSION, LEADER_ID, pid, block.index, block, vote)
            self._save_proposal(db, proposal, vote, RegistrationStatus.PROPOSED)
            return proposal

    def accept_proposal(self, proposal: Proposal | dict[str, Any]) -> Vote:
        p = parse_proposal(proposal)
        self._signer.proposal(p)
        with self._store.transaction() as db:
            self._guard(db)
            existing = self._proposal(db, p.height)
            if existing:
                if existing.to_dict() != p.to_dict():
                    raise ConsensusError(ErrorCode.PROPOSAL_CONFLICT,
                        "Different proposal already accepted at this height", verified_conflict=True)
                return next(v for v in self._votes(db, p.height) if v.node_id == self.config.node_id)
            self._check_extension(db, p.block)
            vote = self._signer.sign(p.proposal_id, p.block)
            self._save_proposal(db, p, vote, RegistrationStatus.CONFIRMING)
            return vote

    def accept_vote(self, vote: Vote | dict[str, Any], *, commit: bool = True) -> VoteResult:
        require(self.config.node_id == LEADER_ID, ErrorCode.NOT_LEADER, "Only A collects votes")
        require(type(commit) is bool, ErrorCode.BAD_FORMAT, "commit must be boolean")
        vote = self._signer.verify(vote)
        with self._store.transaction() as db:
            self._guard(db)
            p = self._proposal(db, vote.height)
            require(p is not None and (vote.proposal_id, vote.block_hash) == (p.proposal_id, p.block.hash),
                    ErrorCode.PROPOSAL_CONFLICT, "Vote does not match a stored proposal")
            existing = self._committed(db, vote.height)
            if existing:
                return VoteResult(VoteStatus.COMMITTED, self._votes(db, vote.height), existing.certificate, existing)
            self._save_vote(db, vote)
            votes = self._votes(db, p.height)
            db.execute("UPDATE registrations SET status='CONFIRMING' WHERE proposal_id=?", (p.proposal_id,))
            if len(votes) < 2:
                return VoteResult(VoteStatus.WAITING, votes)
            cert = Certificate(p.proposal_id, NETWORK_ID, PROTOCOL_VERSION, p.height, p.block.hash, votes)
            self._signer.certificate(cert, p.block)
            if not commit:
                return VoteResult(VoteStatus.QUORUM_READY, votes, cert)
            committed = self._commit(db, p.block, cert).committed
            return VoteResult(VoteStatus.COMMITTED, votes, committed.certificate, committed)

    def _commit(self, db: sqlite3.Connection, block: Block, cert: Certificate) -> CommitResult:
        existing = self._committed(db, block.index)
        if existing:
            if (existing.block.to_dict() != block.to_dict() or existing.certificate is None
                    or existing.certificate.proposal_id != cert.proposal_id):
                raise ConsensusError(ErrorCode.BLOCK_CONFLICT,
                    "Conflicting block or proposal at committed height", verified_conflict=True)
            return CommitResult(CommitStatus.ALREADY_COMMITTED, existing)
        self._check_extension(db, block)
        p = self._proposal(db, block.index)
        if p is not None and (p.proposal_id != cert.proposal_id or p.block.to_dict() != block.to_dict()):
            raise ConsensusError(ErrorCode.PROPOSAL_CONFLICT,
                "Commit conflicts with a local durable proposal/vote lock", verified_conflict=True)
        db.execute("INSERT INTO blocks(height,block_hash,payload) VALUES(?,?,?)", (block.index, block.hash, dump(block)))
        db.execute("INSERT INTO certificates(height,payload) VALUES(?,?)", (block.index, dump(cert)))
        for record in block.records:
            self._register(db, record)
            db.execute("UPDATE registrations SET status='CONFIRMED',proposal_id=?,block_height=? WHERE record_hash=?",
                       (cert.proposal_id, block.index, record.record_hash))
        db.execute("UPDATE proposals SET state='COMMITTED' WHERE height=?", (block.index,))
        return CommitResult(CommitStatus.COMMITTED, CommittedBlock(block, cert))

    def accept_commit(self, block: Block | dict[str, Any],
                      certificate: Certificate | dict[str, Any]) -> CommitResult:
        block = parse_block(block)
        cert = self._signer.certificate(certificate, block)
        with self._store.transaction() as db:
            self._guard(db)
            return self._commit(db, block, cert)

    def verify_committed_block(self, block: Block | dict[str, Any],
                               certificate: Certificate | dict[str, Any] | None) -> CommittedBlock:
        block = parse_block(block)
        if block.index == 0:
            require(block.to_dict() == self._genesis.to_dict(), ErrorCode.HASH_MISMATCH,
                    "Unexpected genesis block")
            require(certificate is None, ErrorCode.INVALID_CERTIFICATE,
                    "Genesis must not have a certificate")
            return CommittedBlock(block, None)
        require(certificate is not None, ErrorCode.INVALID_CERTIFICATE,
                "Committed block lacks a certificate")
        return CommittedBlock(block, self._signer.certificate(certificate, block))

    def get_committed_block(self, index: int) -> CommittedBlock | None:
        uint(index, "index")
        with self._store.transaction() as db:
            self._guard(db)
            return self._committed(db, index)

    def get_status(self) -> NodeStatus:
        with self._store.transaction() as db:
            report = self._validate(db)
            tip = self._tip(db)
            genesis = db.execute("SELECT block_hash FROM blocks WHERE height=0").fetchone()
            height = tip["height"] if tip else None
            p = self._proposal(db, height + 1) if report.is_valid and height is not None else None
            pending = tuple(self._registration(db, row) for row in db.execute(
                "SELECT * FROM registrations WHERE status!='CONFIRMED' ORDER BY record_hash")) if report.is_valid else ()
            return NodeStatus(self.config.node_id, NETWORK_ID, PROTOCOL_VERSION, LEADER_ID,
                height, genesis[0] if genesis else None, tip["block_hash"] if tip else None,
                report.is_valid, report, p, pending, self._votes(db, p.height) if p else ())

    def find_committed_record(self, document_id: str, record_hash: str) -> RecordProof:
        uuid(document_id, "document_id")
        require(is_valid_hash(record_hash), ErrorCode.BAD_FORMAT, "record_hash must be lowercase hex of length 64")
        with self._store.transaction() as db:
            report = self._validate(db)
            if not report.is_valid:
                return RecordProof(ProofStatus.CHAIN_INVALID, report)
            row = db.execute("SELECT * FROM registrations WHERE document_id=? AND record_hash=?",
                             (document_id, record_hash)).fetchone()
            if row is None:
                return RecordProof(ProofStatus.NOT_FOUND, report)
            status = RegistrationStatus(row["status"])
            if status != RegistrationStatus.CONFIRMED:
                return RecordProof(ProofStatus.NOT_CONFIRMED, report,
                                   parse_record(load(row["payload"])), registration_status=status)
            committed = self._committed(db, row["block_height"])
            return RecordProof(ProofStatus.VALID, report, parse_record(load(row["payload"])),
                               committed.block.index, committed.block.hash,
                               committed.block, committed.certificate, status)
