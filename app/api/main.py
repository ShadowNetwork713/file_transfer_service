import asyncio
import hashlib
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timezone
from typing import Annotated

import jwt
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, Field, StrictBool
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.middleware.cors import CORSMiddleware

from app.api.auth_rate_limit import consume_auth_limit
from app.api.config import Settings, load_settings
from app.api.database import create_session_factory, session_scope
from app.api.models import (
    AuditLog,
    BlockchainTransaction,
    Document,
    DocumentPermission,
    Notification,
    RegistrationOutbox,
    User,
    now_utc,
)
from app.api.security import create_access_token, hash_password, read_access_token, verify_password
from app.api.storage import FileTooLargeError, clean_filename, file_path, hash_file, store_upload
from app.consensus.contracts import (
    ConsensusError,
    ErrorCode,
    NodeStatus,
    ProofStatus,
    RecordProof,
    RegistrationStatus,
)
from app.core.hashing import Blake2bHashService
from app.core.record import Record
from app.network.peer_client import PeerClient
from app.network.peer_protocol import PeerError


logger = logging.getLogger(__name__)
MAX_SEARCH_LENGTH = 100
MAX_DOCUMENT_PAGE_SIZE = 100
MAX_USER_PAGE_SIZE = 30


def search_pattern(value: str) -> str:
    cleaned = value.strip()[:MAX_SEARCH_LENGTH]
    escaped = cleaned.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class RegisterInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    password: str = Field(min_length=8, max_length=256)


class LoginInput(BaseModel):
    email: EmailStr
    password: str


class ShareInput(BaseModel):
    receiverId: str


class UserActiveInput(BaseModel):
    active: StrictBool


def fail(status: int, code: str, message: str) -> None:
    raise HTTPException(status_code=status, detail={"code": code, "message": message})


def user_dto(user: User) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "role": user.role,
        "active": user.is_active,
    }


def document_dto(session: Session, document: Document, viewer: User) -> dict:
    transaction = session.scalar(
        select(BlockchainTransaction).where(BlockchainTransaction.document_id == document.id)
    )
    owner = session.get(User, document.owner_id)
    permissions = session.scalars(
        select(DocumentPermission).where(DocumentPermission.document_id == document.id)
    ).all()
    recipients = []
    for permission in permissions:
        receiver = session.get(User, permission.user_id)
        if receiver is not None:
            recipients.append({
                "id": receiver.id,
                "name": receiver.name,
                "email": receiver.email,
                "receivedAt": permission.received_at,
            })
    is_owner = document.owner_id == viewer.id
    return {
        "id": document.id,
        "name": document.filename,
        "ownerId": document.owner_id,
        "ownerName": owner.name if owner else "",
        "size": document.size,
        "mimeType": document.mime_type,
        "fileHash": document.file_hash,
        "createdAt": document.created_at,
        "status": document.status,
        "registrationStatus": transaction.status if transaction else "PENDING",
        "recordHash": transaction.record_hash if transaction and transaction.status == "CONFIRMED" else None,
        "blockIndex": transaction.block_index if transaction else None,
        "blockHash": transaction.block_hash if transaction else None,
        "confirmedAt": transaction.confirmed_at if transaction else None,
        "recipients": recipients,
        "canDownload": document.status == "ACTIVE",
        "canShare": is_owner and document.status == "ACTIVE",
        "canDelete": is_owner and document.status == "ACTIVE" and transaction is not None and transaction.status != "CONFIRMING",
    }


def add_log(session: Session, user_id: str | None, document_id: str | None, action: str) -> None:
    session.add(AuditLog(user_id=user_id, document_id=document_id, action=action, details={}))


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    factory = create_session_factory(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        settings.file_storage_path.mkdir(parents=True, exist_ok=True)
        yield

    application = FastAPI(title="File Transfer Service", lifespan=lifespan)
    application.state.session_factory = factory
    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )
    bearer = HTTPBearer(auto_error=False)

    @application.exception_handler(HTTPException)
    async def http_error(_, exception: HTTPException):
        detail = exception.detail
        if isinstance(detail, dict) and "code" in detail:
            return JSONResponse(
                status_code=exception.status_code,
                content=detail,
                headers=exception.headers,
            )
        return JSONResponse(
            status_code=exception.status_code,
            content={"code": "HTTP_ERROR", "message": str(detail)},
        )

    def get_session():
        yield from session_scope(factory)

    SessionDep = Annotated[Session, Depends(get_session)]

    def current_user(
        session: SessionDep,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> User:
        if credentials is None:
            fail(401, "UNAUTHORIZED", "Требуется вход в систему")
        try:
            user_id = read_access_token(credentials.credentials, settings)
            uuid.UUID(user_id)
        except (jwt.PyJWTError, ValueError):
            fail(401, "INVALID_TOKEN", "Недействительный или истёкший токен")
        user = session.get(User, user_id)
        if user is None or not user.is_active:
            fail(401, "USER_INACTIVE", "Пользователь не найден или заблокирован")
        return user

    UserDep = Annotated[User, Depends(current_user)]

    def current_admin(user: UserDep) -> User:
        if user.role != "admin":
            fail(403, "FORBIDDEN", "Доступно только администратору")
        return user

    AdminDep = Annotated[User, Depends(current_admin)]

    def enforce_auth_limit(
        session: Session,
        request: Request,
        action: str,
        email: str | None = None,
    ) -> None:
        remote_address = request.client.host if request.client is not None else "unknown"
        retry_after = consume_auth_limit(
            session,
            settings.jwt_secret,
            action,
            remote_address,
            email,
        )
        if retry_after:
            raise HTTPException(
                status_code=429,
                detail={"code": "RATE_LIMITED", "message": "Слишком много запросов. Повторите позже"},
                headers={"Retry-After": str(retry_after)},
            )

    def accessible_document(session: Session, document_id: str, user: User) -> Document:
        try:
            uuid.UUID(document_id)
        except ValueError:
            fail(404, "NOT_FOUND", "Документ не найден")
        document = session.get(Document, document_id)
        if document is None:
            fail(404, "NOT_FOUND", "Документ не найден")
        if document.owner_id == user.id:
            return document
        permission = session.scalar(select(DocumentPermission).where(
            DocumentPermission.document_id == document_id,
            DocumentPermission.user_id == user.id,
        ))
        if permission is None:
            fail(404, "NOT_FOUND", "Документ не найден")
        return document

    def find_document_proof(transaction: BlockchainTransaction | None) -> RecordProof | None:
        if transaction is None:
            return None
        services = getattr(application.state, "fts_services", None)
        if services is None:
            return None
        network_state = getattr(services, "state", None)
        if network_state is not None and network_state.halted:
            fail(503, "NETWORK_HALTED", "Работа сети остановлена из-за конфликта цепочек")
        return services.consensus.find_committed_record(
            transaction.document_id,
            transaction.record_hash,
        )

    def has_valid_commit(proof: RecordProof) -> bool:
        if proof.status != ProofStatus.VALID or not proof.validation.is_valid:
            return False
        if proof.record is None or proof.block is None or proof.certificate is None:
            return False
        if proof.block_index is None or proof.block_hash is None:
            return False
        return (
            proof.block.index == proof.block_index
            and proof.block.hash == proof.block_hash
            and proof.certificate.block_hash == proof.block_hash
            and proof.record in proof.block.records
        )

    def proof_matches_document(
        proof: RecordProof,
        transaction: BlockchainTransaction,
        document: Document,
    ) -> bool:
        return (
            proof.record is not None
            and proof.record.document_id == document.id
            and proof.record.record_id == transaction.record_id
            and proof.record.record_hash == transaction.record_hash
            and proof.record.file_hash == document.file_hash
        )

    def network_services():
        services = getattr(application.state, "fts_services", None)
        if services is None:
            fail(503, "NETWORK_UNAVAILABLE", "Состояние сети временно недоступно")
        return services

    def local_status() -> NodeStatus:
        try:
            return network_services().consensus.get_status()
        except ConsensusError as exception:
            if exception.code == ErrorCode.CHAIN_INVALID:
                fail(409, "CHAIN_INVALID", "Локальная цепочка повреждена")
            logger.warning("Не удалось получить состояние консенсуса: %s", exception)
            fail(503, "NETWORK_UNAVAILABLE", "Состояние сети временно недоступно")

    def local_block(index: int):
        try:
            return network_services().consensus.get_committed_block(index)
        except ConsensusError as exception:
            if exception.code == ErrorCode.CHAIN_INVALID:
                fail(409, "CHAIN_INVALID", "Локальная цепочка повреждена")
            logger.warning("Не удалось получить блок %s: %s", index, exception)
            fail(503, "NETWORK_UNAVAILABLE", "Блок временно недоступен")

    def node_dto(status: NodeStatus, *, halted: bool | None = None) -> dict:
        return {
            "nodeId": status.node_id,
            "online": True,
            "leader": status.node_id == status.leader_id,
            "height": status.height,
            "tipHash": status.tip_hash,
            "genesisHash": status.genesis_hash,
            "chainValid": status.chain_valid,
            "halted": halted,
            "pendingShown": len(status.pending_records),
            "proposalHeight": status.current_proposal.height if status.current_proposal else None,
            "voteNodeIds": [vote.node_id for vote in status.votes],
        }

    @application.get("/health")
    def health():
        return {"status": "ok"}

    @application.post("/api/auth/register", status_code=201)
    def register(data: RegisterInput, request: Request, session: SessionDep):
        email = str(data.email).strip().lower()
        enforce_auth_limit(session, request, "register")
        if not data.name.strip():
            fail(422, "INVALID_NAME", "Укажите имя")
        user = User(email=email, name=data.name.strip(), password_hash=hash_password(data.password))
        session.add(user)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            fail(409, "EMAIL_EXISTS", "Пользователь с таким email уже существует")
        return user_dto(user)

    @application.post("/api/auth/login")
    def login(data: LoginInput, request: Request, session: SessionDep):
        email = str(data.email).strip().lower()
        enforce_auth_limit(session, request, "login", email)
        user = session.scalar(select(User).where(User.email == email))
        if user is None or not verify_password(user.password_hash, data.password):
            fail(401, "BAD_CREDENTIALS", "Неверный email или пароль")
        if not user.is_active:
            fail(403, "USER_INACTIVE", "Учётная запись заблокирована")
        add_log(session, user.id, None, "LOGIN")
        session.commit()
        return {
            "accessToken": create_access_token(user, settings),
            "tokenType": "bearer",
            "expiresIn": settings.jwt_ttl_seconds,
            "user": user_dto(user),
        }

    @application.get("/api/users/me")
    def me(user: UserDep):
        return user_dto(user)

    @application.get("/api/users/search")
    def search_users(
        user: UserDep,
        session: SessionDep,
        q: str = "",
        page: int = 1,
        pageSize: int = 30,
    ):
        page = max(page, 1)
        page_size = min(max(pageSize, 1), MAX_USER_PAGE_SIZE)
        query = select(User).where(User.is_active.is_(True), User.id != user.id)
        if q.strip():
            pattern = search_pattern(q)
            query = query.where(or_(
                User.name.ilike(pattern, escape="\\"),
                User.email.ilike(pattern, escape="\\"),
            ))
        total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
        users = session.scalars(
            query.order_by(User.name, User.id).offset((page - 1) * page_size).limit(page_size)
        ).all()
        return {
            "items": [user_dto(item) for item in users],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    @application.post("/api/documents", status_code=201)
    async def upload_document(user: UserDep, session: SessionDep, file: UploadFile = File(...)):
        try:
            storage_key, size, file_hash = await store_upload(file, settings)
        except FileTooLargeError:
            fail(413, "FILE_TOO_LARGE", "Файл превышает допустимый размер")
        document = Document(
            id=str(uuid.uuid4()),
            owner_id=user.id,
            filename=clean_filename(file.filename),
            storage_key=storage_key,
            size=size,
            mime_type=file.content_type or "application/octet-stream",
            file_hash=file_hash,
        )
        record = Record.create(document.id, file_hash, Blake2bHashService())
        try:
            session.add(document)
            session.flush()
            session.add(BlockchainTransaction(
                document_id=document.id,
                record_id=record.record_id,
                record_hash=record.record_hash,
                status="PENDING",
            ))
            session.add(RegistrationOutbox(document_id=document.id, payload=record.to_dict()))
            add_log(session, user.id, document.id, "UPLOAD")
            session.commit()
        except Exception:
            session.rollback()
            file_path(settings, storage_key).unlink(missing_ok=True)
            raise
        return document_dto(session, document, user)

    def list_documents(
        session: Session,
        user: User,
        mode: str,
        q: str,
        page: int,
        page_size: int,
        registration_status: RegistrationStatus | None,
        date_from: date | None,
        date_to: date | None,
    ):
        if date_from is not None and date_to is not None and date_from > date_to:
            fail(422, "INVALID_DATE_RANGE", "Начальная дата позже конечной")
        query = select(Document)
        if mode == "incoming":
            query = query.join(DocumentPermission).where(DocumentPermission.user_id == user.id)
        else:
            query = query.where(Document.owner_id == user.id)
            if mode == "outgoing":
                query = query.where(select(DocumentPermission.id).where(
                    DocumentPermission.document_id == Document.id
                ).exists())
        if q.strip():
            query = query.where(Document.filename.ilike(search_pattern(q), escape="\\"))
        if registration_status is not None:
            query = query.join(BlockchainTransaction).where(
                BlockchainTransaction.status == registration_status.value
            )
        if date_from is not None:
            query = query.where(Document.created_at >= datetime.combine(
                date_from, time.min, tzinfo=timezone.utc
            ))
        if date_to is not None:
            query = query.where(Document.created_at <= datetime.combine(
                date_to, time.max, tzinfo=timezone.utc
            ))
        total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
        documents = session.scalars(
            query.order_by(Document.created_at.desc(), Document.id.desc())
            .offset((page - 1) * page_size).limit(page_size)
        ).all()
        return {
            "items": [document_dto(session, document, user) for document in documents],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    @application.get("/api/documents")
    def owned(
        user: UserDep, session: SessionDep, q: str = "", page: int = 1,
        pageSize: int = 20, registrationStatus: RegistrationStatus | None = None,
        dateFrom: date | None = None, dateTo: date | None = None,
    ):
        page_size = min(max(pageSize, 1), MAX_DOCUMENT_PAGE_SIZE)
        return list_documents(
            session, user, "owned", q, max(page, 1), page_size,
            registrationStatus, dateFrom, dateTo,
        )

    @application.get("/api/documents/incoming")
    def incoming(
        user: UserDep, session: SessionDep, q: str = "", page: int = 1,
        pageSize: int = 20, registrationStatus: RegistrationStatus | None = None,
        dateFrom: date | None = None, dateTo: date | None = None,
    ):
        page_size = min(max(pageSize, 1), MAX_DOCUMENT_PAGE_SIZE)
        return list_documents(
            session, user, "incoming", q, max(page, 1), page_size,
            registrationStatus, dateFrom, dateTo,
        )

    @application.get("/api/documents/outgoing")
    def outgoing(
        user: UserDep, session: SessionDep, q: str = "", page: int = 1,
        pageSize: int = 20, registrationStatus: RegistrationStatus | None = None,
        dateFrom: date | None = None, dateTo: date | None = None,
    ):
        page_size = min(max(pageSize, 1), MAX_DOCUMENT_PAGE_SIZE)
        return list_documents(
            session, user, "outgoing", q, max(page, 1), page_size,
            registrationStatus, dateFrom, dateTo,
        )

    @application.get("/api/documents/{document_id}")
    def get_document(document_id: str, user: UserDep, session: SessionDep):
        return document_dto(session, accessible_document(session, document_id, user), user)

    @application.get("/api/documents/{document_id}/download")
    def download(document_id: str, user: UserDep, session: SessionDep):
        document = accessible_document(session, document_id, user)
        if document.status != "ACTIVE":
            fail(404, "FILE_DELETED", "Файл удалён")
        path = file_path(settings, document.storage_key)
        if not path.is_file():
            fail(503, "FILE_UNAVAILABLE", "Файл временно недоступен")
        current_hash = hash_file(path)
        if current_hash != document.file_hash:
            add_log(session, user.id, document.id, "FILE_CORRUPTED")
            session.commit()
            fail(409, "FILE_CORRUPTED", "Сохранённый файл повреждён")

        transaction = session.scalar(select(BlockchainTransaction).where(
            BlockchainTransaction.document_id == document.id
        ))
        if transaction is not None and transaction.status == "CONFIRMED":
            try:
                proof = find_document_proof(transaction)
            except ConsensusError as exception:
                if exception.code == ErrorCode.CHAIN_INVALID:
                    fail(409, "CHAIN_INVALID", "Локальная цепочка повреждена")
                logger.warning("Не удалось проверить proof документа %s: %s", document.id, exception)
                fail(503, "PROOF_UNAVAILABLE", "Подтверждение временно недоступно")
            if proof is None or proof.status in (ProofStatus.NOT_FOUND, ProofStatus.NOT_CONFIRMED):
                fail(503, "PROOF_UNAVAILABLE", "Подтверждение временно недоступно")
            if not has_valid_commit(proof):
                fail(409, "CHAIN_INVALID", "Подтверждение в локальной цепочке недействительно")
            if not proof_matches_document(proof, transaction, document):
                add_log(session, user.id, document.id, "FILE_CORRUPTED")
                session.commit()
                fail(409, "FILE_CORRUPTED", "Файл не совпадает с подтверждённой записью")

        add_log(session, user.id, document.id, "DOWNLOAD")
        session.commit()
        return FileResponse(path, filename=document.filename, media_type="application/octet-stream")

    @application.post("/api/documents/{document_id}/share")
    def share(document_id: str, data: ShareInput, user: UserDep, session: SessionDep):
        document = accessible_document(session, document_id, user)
        if document.owner_id != user.id:
            fail(403, "FORBIDDEN", "Передать файл может только владелец")
        if document.status != "ACTIVE":
            fail(409, "FILE_DELETED", "Удалённый файл передать нельзя")
        receiver = session.get(User, data.receiverId)
        if receiver is None or not receiver.is_active or receiver.id == user.id:
            fail(422, "INVALID_RECEIVER", "Выберите активного получателя")
        existing = session.scalar(select(DocumentPermission).where(
            DocumentPermission.document_id == document.id,
            DocumentPermission.user_id == receiver.id,
        ))
        if existing is None:
            existing = DocumentPermission(
                document_id=document.id, user_id=receiver.id, granted_by=user.id
            )
            session.add(existing)
            session.add(Notification(
                user_id=receiver.id,
                document_id=document.id,
                type="DOCUMENT_SHARED",
                text=f"{user.name} передал вам документ «{document.filename}»",
            ))
            add_log(session, user.id, document.id, "SHARE")
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = session.scalar(select(DocumentPermission).where(
                    DocumentPermission.document_id == document.id,
                    DocumentPermission.user_id == receiver.id,
                ))
                if existing is None:
                    raise
        return {"documentId": document.id, "receiverId": receiver.id}

    @application.post("/api/documents/{document_id}/received")
    def received(document_id: str, user: UserDep, session: SessionDep):
        document = accessible_document(session, document_id, user)
        permission = session.scalar(select(DocumentPermission).where(
            DocumentPermission.document_id == document.id,
            DocumentPermission.user_id == user.id,
        ))
        if permission is None or document.status != "ACTIVE":
            fail(403, "FORBIDDEN", "Документ не передан вам")
        if permission.received_at is None:
            permission.received_at = now_utc()
            add_log(session, user.id, document.id, "RECEIVED")
            session.commit()
        return {"receivedAt": permission.received_at}

    @application.get("/api/documents/{document_id}/history")
    def history(document_id: str, user: UserDep, session: SessionDep):
        accessible_document(session, document_id, user)
        logs = session.scalars(select(AuditLog).where(
            AuditLog.document_id == document_id
        ).order_by(AuditLog.created_at.desc()).limit(100)).all()
        return {"items": [{
            "id": log.id, "action": log.action, "createdAt": log.created_at
        } for log in logs]}

    @application.post("/api/documents/{document_id}/verify")
    async def verify_document(
        document_id: str,
        user: UserDep,
        session: SessionDep,
        file: UploadFile = File(...),
    ):
        document = accessible_document(session, document_id, user)
        digest = hashlib.blake2b(digest_size=32)
        size = 0
        try:
            while chunk := await file.read(64 * 1024):
                size += len(chunk)
                if size > settings.max_upload_bytes:
                    fail(413, "FILE_TOO_LARGE", "Файл превышает допустимый размер")
                digest.update(chunk)
        finally:
            await file.close()

        current_hash = digest.hexdigest()
        transaction = session.scalar(select(BlockchainTransaction).where(
            BlockchainTransaction.document_id == document.id
        ))
        try:
            proof = await run_in_threadpool(find_document_proof, transaction)
        except ConsensusError as exception:
            if exception.code != ErrorCode.CHAIN_INVALID:
                logger.warning("Не удалось проверить proof документа %s: %s", document.id, exception)
                fail(503, "PROOF_UNAVAILABLE", "Подтверждение временно недоступно")
            proof = None
            chain_invalid = True
        else:
            chain_invalid = False

        status = ProofStatus.NOT_CONFIRMED
        message = "Документ ещё не подтверждён в локальной цепочке"
        if proof is None and transaction is not None and transaction.status == "CONFIRMED":
            message = "Подтверждение на этой ноде пока недоступно"
        registered_hash = None
        block_index = None
        record_hash = None

        if chain_invalid or (proof is not None and proof.status == ProofStatus.CHAIN_INVALID):
            status = ProofStatus.CHAIN_INVALID
            message = "Локальная цепочка повреждена"
        elif proof is not None and proof.status == ProofStatus.VALID:
            if not has_valid_commit(proof):
                status = ProofStatus.CHAIN_INVALID
                message = "Подтверждение в локальной цепочке недействительно"
            else:
                registered_hash = proof.record.file_hash
                block_index = proof.block_index
                record_hash = proof.record.record_hash
                if transaction is None or not proof_matches_document(proof, transaction, document):
                    status = ProofStatus.INVALID
                    message = "Данные документа не совпадают с подтверждённой записью"
                elif current_hash != registered_hash:
                    status = ProofStatus.INVALID
                    message = "Файл не совпадает с подтверждённой записью"
                else:
                    status = ProofStatus.VALID
                    message = "Целостность файла подтверждена"
        elif proof is not None and proof.status == ProofStatus.INVALID:
            status = ProofStatus.INVALID
            message = "Подтверждённая запись недействительна"

        return {
            "status": status,
            "currentHash": current_hash,
            "registeredHash": registered_hash,
            "blockIndex": block_index,
            "recordHash": record_hash,
            "message": message,
        }

    @application.delete("/api/documents/{document_id}")
    def delete_document(document_id: str, user: UserDep, session: SessionDep):
        document = accessible_document(session, document_id, user)
        if document.owner_id != user.id:
            fail(403, "FORBIDDEN", "Удалить файл может только владелец")
        transaction = session.scalar(select(BlockchainTransaction).where(
            BlockchainTransaction.document_id == document.id
        ))
        if transaction is not None and transaction.status == "CONFIRMING":
            fail(409, "CONFIRMING", "Дождитесь завершения согласования")
        path = file_path(settings, document.storage_key)
        removed_path = path.with_name(f".deleted-{document.storage_key}")
        if document.status != "DELETED":
            try:
                file_exists = path.exists()
                if file_exists:
                    path.replace(removed_path)
            except OSError as exception:
                logger.error("Не удалось подготовить удаление файла %s: %s", document.id, exception)
                fail(503, "FILE_UNAVAILABLE", "Файл временно недоступен")
            document.status = "DELETED"
            document.deleted_at = now_utc()
            outbox = session.scalar(select(RegistrationOutbox).where(
                RegistrationOutbox.document_id == document.id
            ))
            if outbox is not None and transaction is not None and transaction.status != "CONFIRMED":
                outbox.state = "CANCELLED"
            session.query(DocumentPermission).filter(
                DocumentPermission.document_id == document.id
            ).delete(synchronize_session=False)
            add_log(session, user.id, document.id, "DELETE")
            try:
                session.commit()
            except Exception:
                session.rollback()
                if file_exists:
                    try:
                        removed_path.replace(path)
                    except OSError:
                        logger.exception("Не удалось восстановить файл %s после отката", document.id)
                        fail(503, "FILE_UNAVAILABLE", "Не удалось восстановить файл после ошибки удаления")
                raise
        try:
            if removed_path.exists():
                removed_path.unlink(missing_ok=True)
        except OSError:
            logger.exception("Не удалось очистить удалённый файл %s", document.id)
        return {"status": "DELETED"}

    @application.get("/api/notifications")
    def notifications(user: UserDep, session: SessionDep):
        items = session.scalars(select(Notification).where(
            Notification.user_id == user.id
        ).order_by(Notification.created_at.desc()).limit(100)).all()
        return {"items": [{
            "id": item.id,
            "documentId": item.document_id,
            "text": item.text,
            "read": item.is_read,
            "createdAt": item.created_at,
        } for item in items]}

    @application.patch("/api/notifications/{notification_id}/read")
    def read_notification(notification_id: str, user: UserDep, session: SessionDep):
        item = session.get(Notification, notification_id)
        if item is None or item.user_id != user.id:
            fail(404, "NOT_FOUND", "Уведомление не найдено")
        item.is_read = True
        session.commit()
        return {"read": True}

    @application.get("/api/admin/users")
    def admin_users(
        admin: AdminDep,
        session: SessionDep,
        q: str = "",
        active: bool | None = None,
        page: int = 1,
        pageSize: int = 20,
    ):
        page = max(page, 1)
        page_size = min(max(pageSize, 1), MAX_DOCUMENT_PAGE_SIZE)
        query = select(User)
        if q.strip():
            pattern = search_pattern(q)
            query = query.where(or_(
                User.name.ilike(pattern, escape="\\"),
                User.email.ilike(pattern, escape="\\"),
            ))
        if active is not None:
            query = query.where(User.is_active.is_(active))
        total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
        users = session.scalars(
            query.order_by(User.created_at.desc(), User.id.desc())
            .offset((page - 1) * page_size).limit(page_size)
        ).all()
        return {
            "items": [{**user_dto(item), "createdAt": item.created_at} for item in users],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    @application.patch("/api/admin/users/{user_id}/active")
    def admin_set_user_active(
        user_id: str,
        data: UserActiveInput,
        admin: AdminDep,
        session: SessionDep,
    ):
        try:
            uuid.UUID(user_id)
        except ValueError:
            fail(404, "NOT_FOUND", "Пользователь не найден")
        target = session.get(User, user_id)
        if target is None:
            fail(404, "NOT_FOUND", "Пользователь не найден")
        if target.id == admin.id and not data.active:
            fail(409, "SELF_BLOCK", "Нельзя заблокировать свой аккаунт")
        if target.is_active != data.active:
            target.is_active = data.active
            session.add(AuditLog(
                user_id=admin.id,
                action="USER_UNBLOCK" if data.active else "USER_BLOCK",
                details={"targetUserId": target.id},
            ))
            session.commit()
        return {**user_dto(target), "createdAt": target.created_at}

    @application.get("/api/admin/logs")
    def admin_logs(
        admin: AdminDep,
        session: SessionDep,
        action: str = "",
        level: str = "",
        page: int = 1,
        pageSize: int = 20,
    ):
        page = max(page, 1)
        page_size = min(max(pageSize, 1), MAX_DOCUMENT_PAGE_SIZE)
        query = select(AuditLog)
        if action.strip():
            query = query.where(AuditLog.action == action.strip()[:60])
        if level.strip():
            query = query.where(AuditLog.level == level.strip()[:20])
        total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
        logs = session.scalars(
            query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .offset((page - 1) * page_size).limit(page_size)
        ).all()
        return {
            "items": [{
                "id": item.id,
                "userId": item.user_id,
                "documentId": item.document_id,
                "nodeId": item.node_id,
                "action": item.action,
                "level": item.level,
                "details": item.details,
                "createdAt": item.created_at,
            } for item in logs],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    @application.get("/api/admin/consensus")
    async def admin_consensus(admin: AdminDep):
        services = network_services()
        status = await run_in_threadpool(local_status)
        return {
            "node": node_dto(status, halted=services.state.halted),
            "networkId": status.network_id,
            "protocolVersion": status.protocol_version,
            "leaderId": status.leader_id,
            "validation": status.validation.to_dict(),
            "currentProposal": status.current_proposal.to_dict() if status.current_proposal else None,
            "votes": [vote.to_dict() for vote in status.votes],
        }

    @application.get("/api/admin/nodes")
    async def admin_nodes(admin: AdminDep):
        services = network_services()
        status = await run_in_threadpool(local_status)
        nodes = {services.settings.node_id: node_dto(status, halted=services.state.halted)}
        client = PeerClient(services.settings, services.auth,
                            timeout=min(2.0, services.settings.http_timeout), retries=0)
        remote_ids = [node_id for node_id in services.settings.peers
                      if node_id != services.settings.node_id]

        async def load_remote(node_id: str) -> dict:
            try:
                remote = await client.status(node_id)
                return node_dto(remote)
            except PeerError as exception:
                return {"nodeId": node_id, "online": False, "errorCode": exception.code}

        try:
            remote_nodes = await asyncio.gather(*(load_remote(node_id) for node_id in remote_ids))
        finally:
            await client.close()
        for node in remote_nodes:
            nodes[node["nodeId"]] = node
        return {"items": [nodes[node_id] for node_id in services.settings.peers]}

    @application.get("/api/admin/blocks")
    async def admin_blocks(admin: AdminDep, page: int = 1, pageSize: int = 20):
        status = await run_in_threadpool(local_status)
        if not status.chain_valid or status.height is None:
            fail(409, "CHAIN_INVALID", "Локальная цепочка повреждена")
        page = max(page, 1)
        page_size = min(max(pageSize, 1), MAX_DOCUMENT_PAGE_SIZE)
        total = status.height + 1
        first_index = status.height - (page - 1) * page_size
        indexes = range(first_index, max(first_index - page_size, -1), -1)
        items = []
        for index in indexes:
            committed = await run_in_threadpool(local_block, index)
            if committed is None:
                fail(409, "CHAIN_INVALID", "Блок исчез из локальной цепочки")
            items.append({
                "index": committed.block.index,
                "timestamp": committed.block.timestamp,
                "hash": committed.block.hash,
                "prevHash": committed.block.prev_hash,
                "recordCount": len(committed.block.records),
                "voteNodeIds": [vote.node_id for vote in committed.certificate.votes]
                if committed.certificate else [],
            })
        return {"items": items, "total": total, "page": page, "pageSize": page_size}

    @application.get("/api/admin/blocks/{index}")
    async def admin_block(index: int, admin: AdminDep):
        if index < 0:
            fail(404, "NOT_FOUND", "Блок не найден")
        committed = await run_in_threadpool(local_block, index)
        if committed is None:
            fail(404, "NOT_FOUND", "Блок не найден")
        return committed.to_dict()

    return application
