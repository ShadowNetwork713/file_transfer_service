import sqlite3
from typing import Any

from app.chain_store.sqlite import load
from app.consensus.contracts import LEADER_ID, Certificate, ConsensusError, ErrorCode, Proposal, RegistrationStatus, ValidationIssue, ValidationResult, Vote
from app.consensus.crypto import NodeSigner
from app.consensus.validation import parse_block, parse_proposal, parse_record, require
from app.core.block import Block
from app.core.record import Record


def validate_storage(db: sqlite3.Connection, *, expected_metadata: dict[str, Any],
                     genesis: Block, signer: NodeSigner, node_id: str) -> ValidationResult:
    issues: list[ValidationIssue] = []

    def issue(code: str, message: str, index: int | None = None) -> None:
        issues.append(ValidationIssue(code, message, index))

    try:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            issue("SQLITE_INTEGRITY", "SQLite integrity check failed")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            issue("FOREIGN_KEY", "SQLite foreign key check failed")
        metadata = {row[0]: load(row[1]) for row in db.execute("SELECT key,value FROM metadata")}
        if metadata != expected_metadata:
            issue("METADATA_MISMATCH", "Stored network, node, genesis or trust keys differ from configuration")
        blocks: dict[int, Block] = {}
        certificates: dict[int, Certificate] = {}
        registered: dict[str, tuple[Record, int, str]] = {}
        record_ids: set[str] = set()
        previous: Block | None = None
        rows = db.execute("SELECT * FROM blocks ORDER BY height").fetchall()
        if not rows:
            issue("GENESIS_INVALID", "Missing genesis; database was not reinitialized")
        for expected, row in enumerate(rows):
            height = row["height"]
            try:
                block = parse_block(load(row["payload"]))
                require(height == expected == block.index, ErrorCode.INDEX_MISMATCH, "Non-contiguous block indices")
                require(block.hash == row["block_hash"], ErrorCode.HASH_MISMATCH, "Stored block index hash mismatch")
                if height == 0:
                    require(block.to_dict() == genesis.to_dict(), ErrorCode.CHAIN_INVALID, "Unexpected genesis")
                    require(db.execute("SELECT 1 FROM certificates WHERE height=0").fetchone() is None,
                            ErrorCode.INVALID_CERTIFICATE, "Genesis must not have a certificate")
                else:
                    require(previous is not None and block.prev_hash == previous.hash,
                            ErrorCode.PREV_HASH_MISMATCH, "Broken previous-block link")
                    cert_row = db.execute("SELECT payload FROM certificates WHERE height=?", (height,)).fetchone()
                    require(cert_row is not None, ErrorCode.INVALID_CERTIFICATE, "Committed block lacks a certificate")
                    cert = signer.certificate(load(cert_row[0]), block)
                    certificates[height] = cert
                    for record in block.records:
                        require(record.record_hash not in registered and record.record_id not in record_ids,
                                ErrorCode.RECORD_CONFLICT, "Repeated record in committed chain")
                        registered[record.record_hash] = (record, height, cert.proposal_id)
                        record_ids.add(record.record_id)
                blocks[height] = block
                previous = block
            except (ConsensusError, ValueError, TypeError, KeyError) as error:
                issue(getattr(error, "code", "BAD_FORMAT"), str(error), height)
                previous = None

        proposals: dict[int, Proposal] = {}
        for row in db.execute("SELECT * FROM proposals ORDER BY height"):
            try:
                p = parse_proposal(load(row["payload"]))
                signer.proposal(p)
                require((p.height, p.proposal_id) == (row["height"], row["proposal_id"]),
                        ErrorCode.PROPOSAL_CONFLICT, "Proposal index differs from payload")
                if row["state"] == "ACTIVE":
                    tip = db.execute("SELECT * FROM blocks ORDER BY height DESC LIMIT 1").fetchone()
                    require(tip is not None and p.height == tip["height"] + 1
                            and p.block.prev_hash == tip["block_hash"],
                            ErrorCode.PROPOSAL_CONFLICT, "Active proposal does not extend tip")
                    require(all(r.record_hash not in registered and r.record_id not in record_ids
                                for r in p.block.records), ErrorCode.RECORD_CONFLICT,
                            "Active proposal repeats a committed record")
                else:
                    require(p.height in blocks and blocks[p.height].to_dict() == p.block.to_dict()
                            and p.height in certificates
                            and certificates[p.height].proposal_id == p.proposal_id,
                            ErrorCode.PROPOSAL_CONFLICT, "Committed proposal differs from chain")
                proposals[p.height] = p
            except (ConsensusError, ValueError, TypeError, KeyError) as error:
                issue(getattr(error, "code", "BAD_FORMAT"), str(error), row["height"])

        found: set[str] = set()
        for row in db.execute("SELECT * FROM registrations"):
            try:
                record = parse_record(load(row["payload"]))
                require((record.record_hash, record.record_id, record.document_id)
                        == (row["record_hash"], row["record_id"], row["document_id"]),
                        ErrorCode.RECORD_CONFLICT, "Registration index differs from payload")
                if row["status"] == RegistrationStatus.CONFIRMED:
                    require(record.record_hash in registered, ErrorCode.RECORD_CONFLICT,
                            "Confirmed registration is absent from chain")
                    expected_record, height, pid = registered[record.record_hash]
                    require(record == expected_record and height == row["block_height"] and pid == row["proposal_id"],
                            ErrorCode.RECORD_CONFLICT, "Confirmed registration proof index mismatch")
                    found.add(record.record_hash)
                else:
                    require(row["block_height"] is None and record.record_hash not in registered
                            and record.record_id not in record_ids,
                            ErrorCode.RECORD_CONFLICT, "Pending registration conflicts with chain")
                    if row["status"] in (RegistrationStatus.PROPOSED, RegistrationStatus.CONFIRMING):
                        require(any(p.proposal_id == row["proposal_id"] and record in p.block.records
                                    for p in proposals.values()), ErrorCode.PROPOSAL_CONFLICT,
                                "Registration refers to a missing proposal")
                    else:
                        require(row["proposal_id"] is None, ErrorCode.PROPOSAL_CONFLICT,
                                "Unproposed registration has a proposalId")
            except (ConsensusError, ValueError, TypeError, KeyError) as error:
                issue(getattr(error, "code", "BAD_FORMAT"), str(error), row["block_height"])
        if found != set(registered):
            issue("RECORD_INDEX_MISMATCH", "Committed records are missing from registration index")

        vote_index: dict[tuple[int, str], Vote] = {}
        for row in db.execute("SELECT * FROM votes"):
            try:
                vote = signer.verify(load(row["payload"]))
                p = proposals.get(row["height"])
                require(p is not None and vote.node_id == row["node_id"]
                        and (vote.proposal_id, vote.height, vote.block_hash)
                        == (p.proposal_id, p.height, p.block.hash), ErrorCode.VOTE_CONFLICT,
                        "Persisted vote differs from its proposal")
                vote_index[(vote.height, vote.node_id)] = vote
            except (ConsensusError, ValueError, TypeError, KeyError) as error:
                issue(getattr(error, "code", "BAD_FORMAT"), str(error), row["height"])
        locked: set[int] = set()
        for row in db.execute("SELECT * FROM vote_locks"):
            p = proposals.get(row["height"])
            vote = vote_index.get((row["height"], node_id))
            if (p is None or vote is None or row["node_id"] != node_id
                    or (row["proposal_id"], row["block_hash"]) != (p.proposal_id, p.block.hash)):
                issue("VOTE_LOCK_MISMATCH", "Persisted local vote lock is inconsistent", row["height"])
            locked.add(row["height"])
        for height, p in proposals.items():
            if height not in locked or vote_index.get((height, LEADER_ID)) != p.leader_vote:
                issue("VOTE_LOCK_MISMATCH", "Proposal lacks durable local lock or leader vote", height)
            for r in p.block.records:
                row = db.execute("SELECT * FROM registrations WHERE record_hash=?", (r.record_hash,)).fetchone()
                if row is None or row["proposal_id"] != p.proposal_id:
                    issue("RECORD_INDEX_MISMATCH", "Proposal record is missing from registration state", height)
    except (sqlite3.Error, ValueError, TypeError, KeyError) as error:
        issue("STORAGE_INVALID", f"Cannot validate local storage: {type(error).__name__}")
    return ValidationResult(tuple(issues))
