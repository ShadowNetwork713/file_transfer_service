import hashlib
import uuid
from contextlib import asynccontextmanager
from typing import Annotated

import jwt
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.middleware.cors import CORSMiddleware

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
from app.core.hashing import Blake2bHashService
from app.core.record import Record


class RegisterInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    password: str = Field(min_length=8, max_length=256)


class LoginInput(BaseModel):
    email: EmailStr
    password: str


class ShareInput(BaseModel):
    receiverId: str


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
            return JSONResponse(status_code=exception.status_code, content=detail)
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

    @application.get("/health")
    def health():
        return {"status": "ok"}

    @application.post("/api/auth/register", status_code=201)
    def register(data: RegisterInput, session: SessionDep):
        email = str(data.email).strip().lower()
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
    def login(data: LoginInput, session: SessionDep):
        email = str(data.email).strip().lower()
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
    def search_users(user: UserDep, session: SessionDep, q: str = ""):
        query = select(User).where(User.is_active.is_(True), User.id != user.id)
        if q.strip():
            pattern = f"%{q.strip()[:100]}%"
            query = query.where(or_(User.name.ilike(pattern), User.email.ilike(pattern)))
        users = session.scalars(query.order_by(User.name).limit(30)).all()
        return {"items": [user_dto(item) for item in users]}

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
        session.add(document)
        session.add(BlockchainTransaction(
            document_id=document.id,
            record_id=record.record_id,
            record_hash=record.record_hash,
            status="PENDING",
        ))
        session.add(RegistrationOutbox(document_id=document.id, payload=record.to_dict()))
        add_log(session, user.id, document.id, "UPLOAD")
        try:
            session.commit()
        except Exception:
            session.rollback()
            file_path(settings, storage_key).unlink(missing_ok=True)
            raise
        return document_dto(session, document, user)

    def list_documents(session: Session, user: User, mode: str, q: str, page: int, page_size: int):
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
            query = query.where(Document.filename.ilike(f"%{q.strip()[:100]}%"))
        total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
        documents = session.scalars(
            query.order_by(Document.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
        ).all()
        return {
            "items": [document_dto(session, document, user) for document in documents],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    @application.get("/api/documents")
    def owned(user: UserDep, session: SessionDep, q: str = "", page: int = 1, pageSize: int = 20):
        return list_documents(session, user, "owned", q, max(page, 1), min(max(pageSize, 1), 100))

    @application.get("/api/documents/incoming")
    def incoming(user: UserDep, session: SessionDep, q: str = "", page: int = 1, pageSize: int = 20):
        return list_documents(session, user, "incoming", q, max(page, 1), min(max(pageSize, 1), 100))

    @application.get("/api/documents/outgoing")
    def outgoing(user: UserDep, session: SessionDep, q: str = "", page: int = 1, pageSize: int = 20):
        return list_documents(session, user, "outgoing", q, max(page, 1), min(max(pageSize, 1), 100))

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
        if hash_file(path) != document.file_hash:
            add_log(session, user.id, document.id, "FILE_CORRUPTED")
            session.commit()
            fail(409, "FILE_CORRUPTED", "Сохранённый файл повреждён")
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
        return {
            "status": "NOT_CONFIRMED",
            "currentHash": digest.hexdigest(),
            "registeredHash": None,
            "blockIndex": None,
            "recordHash": None,
            "message": "Проверка по подтверждённой цепочке пока недоступна",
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
        if document.status != "DELETED":
            path = file_path(settings, document.storage_key)
            removed_path = path.with_name(f".deleted-{document.storage_key}")
            file_exists = path.exists()
            if file_exists:
                path.replace(removed_path)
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
                    removed_path.replace(path)
                raise
            if file_exists:
                removed_path.unlink(missing_ok=True)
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

    return application
