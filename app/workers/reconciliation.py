import logging
from datetime import datetime, timezone

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.api.models import BlockchainTransaction, RegistrationOutbox
from app.consensus.contracts import ConsensusServiceProtocol, ProofStatus, RecordProof
from app.workers.outbox import OutboxRepository

logger = logging.getLogger(__name__)
RANK = {"PENDING": 0, "PROPOSED": 1, "CONFIRMING": 2, "CONFIRMED": 3}


class Reconciler:
    def __init__(self, repository: OutboxRepository, consensus: ConsensusServiceProtocol):
        self.repository = repository
        self.consensus = consensus
        self._cursor = ""

    def _batch(self, after: str) -> list[tuple[str, str, str]]:
        with self.repository.transaction() as session:
            return list(session.execute(select(BlockchainTransaction.id,
                BlockchainTransaction.document_id, BlockchainTransaction.record_hash).where(
                BlockchainTransaction.status != "CONFIRMED", BlockchainTransaction.id > after
            ).order_by(BlockchainTransaction.id).limit(100)).tuples())

    def _apply(self, tx_id: str, proof: RecordProof) -> None:
        with self.repository.transaction() as session:
            document_id = session.scalar(select(BlockchainTransaction.document_id).where(BlockchainTransaction.id == tx_id))
            if document_id is None:
                return
            
            outbox = session.scalar(select(RegistrationOutbox).where(
                RegistrationOutbox.document_id == document_id).with_for_update())
            tx = session.scalar(select(BlockchainTransaction).where(BlockchainTransaction.id == tx_id).with_for_update())
            if tx is None or tx.status == "CONFIRMED":
                return
            if proof.record is None or (proof.record.document_id, proof.record.record_hash) != (tx.document_id, tx.record_hash):
                return
            if proof.status == ProofStatus.VALID and proof.validation.is_valid and proof.block is not None and proof.certificate is not None:
                tx.status, tx.block_index, tx.block_hash = "CONFIRMED", proof.block_index, proof.block_hash
                tx.confirmed_at = tx.confirmed_at or datetime.now(timezone.utc)
                tx.error_code = tx.error_message = None
                if outbox is not None and outbox.state != "CANCELLED":
                    outbox.state, outbox.lease_until = "DELIVERED", None
                logger.info("reconciled documentId=%s recordHash=%s blockHash=%s height=%s",
                            tx.document_id, tx.record_hash, tx.block_hash, tx.block_index)
            elif proof.status == ProofStatus.NOT_CONFIRMED:
                stage = proof.registration_status
                if stage in RANK and RANK[stage] > RANK.get(tx.status, -1) and stage != "CONFIRMED":
                    tx.status = stage

    async def step(self) -> None:
        batch = await run_in_threadpool(self._batch, self._cursor)
        if not batch:
            self._cursor = ""
            return
        for tx_id, document_id, record_hash in batch:
            proof = await run_in_threadpool(self.consensus.find_committed_record, document_id, record_hash)
            if proof.status == ProofStatus.CHAIN_INVALID:
                logger.error("reconciliation_paused code=CHAIN_INVALID")
                return
            await run_in_threadpool(self._apply, tx_id, proof)
        self._cursor = batch[-1][0]
