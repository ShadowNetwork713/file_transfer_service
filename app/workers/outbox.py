import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from app.api.models import BlockchainTransaction, Document, RegistrationOutbox
from app.consensus.contracts import ConsensusError
from app.consensus.validation import parse_record
from app.network.coordinator import Coordinator
from app.network.peer_protocol import PeerError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Lease:
    outbox_id: str
    document_id: str
    token: int
    payload: dict[str, Any]


class OutboxRepository:
    def __init__(self, sessions: sessionmaker[Session], lease_seconds: float = 60):
        if sessions.kw["bind"].dialect.name != "postgresql":
            raise ValueError("Outbox lease requires PostgreSQL, not an SQLite substitute")
        self.sessions = sessions
        self.lease_seconds = lease_seconds

    @contextmanager
    def transaction(self):
        with self.sessions.begin() as session:
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            session.execute(text("SET LOCAL lock_timeout = '2s'"))
            yield session

    def claim(self) -> Lease | None:
        with self.transaction() as session:
            row = session.scalar(select(RegistrationOutbox).join(Document,
                Document.id == RegistrationOutbox.document_id).join(BlockchainTransaction,
                BlockchainTransaction.document_id == Document.id).where(
                Document.status == "ACTIVE", BlockchainTransaction.status.not_in(("CONFIRMED", "FAILED")),
                or_(and_(RegistrationOutbox.state == "PENDING", or_(RegistrationOutbox.next_attempt_at.is_(None),
                        RegistrationOutbox.next_attempt_at <= func.clock_timestamp())),
                    and_(RegistrationOutbox.state == "LEASED", RegistrationOutbox.lease_until <= func.clock_timestamp()))
            ).order_by(RegistrationOutbox.created_at, RegistrationOutbox.id).limit(1)
                .with_for_update(skip_locked=True, of=RegistrationOutbox))
            if row is None:
                return None
            recovered = row.state == "LEASED"
            now = session.scalar(select(func.clock_timestamp()))
            row.attempt_count += 1
            row.state = "LEASED"
            row.lease_until = now + timedelta(seconds=self.lease_seconds)
            row.updated_at = now
            result = Lease(row.id, row.document_id, row.attempt_count, dict(row.payload))
        logger.info("outbox_claim id=%s token=%s recovered=%s", result.outbox_id, result.token, recovered)
        return result

    @staticmethod
    def _owned(lease: Lease):
        return (RegistrationOutbox.id == lease.outbox_id, RegistrationOutbox.state == "LEASED",
                RegistrationOutbox.attempt_count == lease.token,
                RegistrationOutbox.lease_until > func.clock_timestamp())

    def active(self, lease: Lease) -> bool:
        with self.transaction() as session:
            return session.scalar(select(RegistrationOutbox.id).join(Document).where(
                *self._owned(lease), Document.status == "ACTIVE")) is not None

    def finish(self, lease: Lease, *, error_code: str | None = None, stage: str | None = None) -> bool:
        with self.transaction() as session:
            now = session.scalar(select(func.clock_timestamp()))
            changed = session.execute(update(RegistrationOutbox).where(*self._owned(lease)).values(
                state="DELIVERED" if error_code is None else "PENDING", lease_until=None,
                next_attempt_at=None if error_code is None else now + timedelta(seconds=min(2**min(lease.token, 8), 300)),
                last_error=error_code, updated_at=now).returning(RegistrationOutbox.id)).first()
            if not changed:
                return False
            tx = session.scalar(select(BlockchainTransaction).where(
                BlockchainTransaction.document_id == lease.document_id).with_for_update())
            if tx is not None and tx.status != "CONFIRMED":
                if error_code in ("BAD_FORMAT", "HASH_MISMATCH", "RECORD_CONFLICT"):
                    tx.status, tx.error_code = "FAILED", error_code
                    tx.error_message = "Stable outbox record was rejected permanently"
                elif stage in ("PROPOSED", "CONFIRMING") and tx.status in ("PENDING", "PROPOSED"):
                    tx.status = stage
        logger.info("outbox_finish id=%s token=%s code=%s", lease.outbox_id, lease.token, error_code or "DELIVERED")
        return True


class OutboxWorker:
    def __init__(self, repository: OutboxRepository, coordinator: Coordinator):
        self.repository = repository
        self.coordinator = coordinator

    async def step(self) -> bool:
        from starlette.concurrency import run_in_threadpool

        self.coordinator.services.state.ensure_running()
        lease = await run_in_threadpool(self.repository.claim)
        if lease is None:
            return False
        try:
            record = parse_record(lease.payload)
            if record.document_id != lease.document_id:
                raise PeerError("RECORD_CONFLICT", "Outbox document identity mismatch", 400)
            if not await run_in_threadpool(self.repository.active, lease):
                return False
            receipt = await self.coordinator.deliver(record)
            await run_in_threadpool(self.repository.finish, lease, stage=receipt.status)
        except (ConsensusError, PeerError) as error:
            await run_in_threadpool(self.repository.finish, lease, error_code=str(error.code))
        return True
