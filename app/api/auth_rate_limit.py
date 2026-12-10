import hashlib
import hmac
import math
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.api.models import AuthRateLimit

WINDOW = timedelta(minutes=15)
LOGIN_EMAIL_LIMIT = 10
LOGIN_IP_LIMIT = 60
REGISTER_IP_LIMIT = 10


def scope_key(secret: str, scope: str, value: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{scope}:{value}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{scope}:{digest}"


def consume_auth_limit(
    session: Session,
    secret: str,
    action: str,
    remote_address: str,
    email: str | None = None,
) -> int:
    if action == "login" and email is not None:
        scopes = (
            (scope_key(secret, "login-ip", remote_address), LOGIN_IP_LIMIT),
            (scope_key(secret, "login-email", email), LOGIN_EMAIL_LIMIT),
        )
    elif action == "register":
        scopes = ((scope_key(secret, "register-ip", remote_address), REGISTER_IP_LIMIT),)
    else:
        raise ValueError("Некорректное действие для ограничения запросов")

    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        insert = postgres_insert
    elif dialect == "sqlite":
        insert = sqlite_insert
    else:
        raise RuntimeError("Ограничение запросов требует PostgreSQL или SQLite")

    now = datetime.now(timezone.utc)
    expired_before = now - WINDOW
    session.execute(delete(AuthRateLimit).where(
        AuthRateLimit.window_started_at <= expired_before
    ))

    for key, limit in scopes:
        expired = AuthRateLimit.window_started_at <= expired_before
        statement = insert(AuthRateLimit).values(
            scope_key=key,
            attempts=1,
            window_started_at=now,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[AuthRateLimit.scope_key],
            set_={
                "attempts": case(
                    (expired, 1),
                    (AuthRateLimit.attempts >= limit + 1, limit + 1),
                    else_=AuthRateLimit.attempts + 1,
                ),
                "window_started_at": case(
                    (expired, now),
                    else_=AuthRateLimit.window_started_at,
                ),
            },
        ).returning(AuthRateLimit.attempts, AuthRateLimit.window_started_at)
        attempts, window_started_at = session.execute(statement).one()
        if attempts > limit:
            started_at = window_started_at
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=timezone.utc)
            retry_after = math.ceil((started_at + WINDOW - now).total_seconds())
            session.commit()
            return max(retry_after, 1)

    session.commit()
    return 0
