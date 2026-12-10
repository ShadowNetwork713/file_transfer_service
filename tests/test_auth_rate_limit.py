import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select

from app.api.auth_rate_limit import (
    LOGIN_EMAIL_LIMIT,
    LOGIN_IP_LIMIT,
    REGISTER_IP_LIMIT,
    scope_key,
)
from app.api.config import Settings
from app.api.database import Base
from app.api.main import create_app
from app.api.models import AuthRateLimit


class AuthRateLimitTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        settings = Settings(
            database_url=f"sqlite:///{(root / 'business.db').as_posix()}",
            jwt_secret="test-secret-with-more-than-thirty-two-characters",
            jwt_ttl_seconds=3600,
            cors_origins=("http://localhost:3000",),
            file_storage_path=root / "files",
            max_upload_bytes=1024,
        )
        engine = create_engine(settings.database_url)
        Base.metadata.create_all(engine)
        engine.dispose()
        self.settings = settings
        self.apps = [create_app(settings), create_app(settings)]
        self.clients = [TestClient(app) for app in self.apps]

    def tearDown(self):
        for client, app in zip(self.clients, self.apps):
            client.close()
            app.state.session_factory.kw["bind"].dispose()
        self.temporary.cleanup()

    def test_login_limit_is_shared_and_expires(self):
        email = "limited@example.com"
        password = "correct-password"
        registered = self.clients[0].post("/api/auth/register", json={
            "name": "Тест", "email": email, "password": password,
        })
        self.assertEqual(registered.status_code, 201)

        for attempt in range(LOGIN_EMAIL_LIMIT):
            response = self.clients[attempt % 2].post("/api/auth/login", json={
                "email": email, "password": "wrong-password",
            })
            self.assertEqual(response.status_code, 401)

        blocked = self.clients[1].post("/api/auth/login", json={
            "email": email, "password": password,
        })
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()["code"], "RATE_LIMITED")
        self.assertGreater(int(blocked.headers["Retry-After"]), 0)

        with self.apps[0].state.session_factory() as session:
            limits = session.scalars(select(AuthRateLimit)).all()
            for limit in limits:
                limit.window_started_at = datetime.now(timezone.utc) - timedelta(minutes=16)
            session.commit()

        recovered = self.clients[1].post("/api/auth/login", json={
            "email": email, "password": password,
        })
        self.assertEqual(recovered.status_code, 200)

    def test_registration_limit_is_shared(self):
        for attempt in range(REGISTER_IP_LIMIT):
            response = self.clients[attempt % 2].post("/api/auth/register", json={
                "name": "Тест",
                "email": f"registration-{attempt}@example.com",
                "password": "correct-password",
            })
            self.assertEqual(response.status_code, 201)

        blocked = self.clients[0].post("/api/auth/register", json={
            "name": "Тест",
            "email": "registration-blocked@example.com",
            "password": "correct-password",
        })
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()["code"], "RATE_LIMITED")

    def test_expired_entries_are_removed_and_blocked_ip_cannot_add_email_keys(self):
        login_ip_key = scope_key(self.settings.jwt_secret, "login-ip", "testclient")
        with self.apps[0].state.session_factory() as session:
            session.add(AuthRateLimit(
                scope_key=login_ip_key,
                attempts=LOGIN_IP_LIMIT,
                window_started_at=datetime.now(timezone.utc),
            ))
            session.add(AuthRateLimit(
                scope_key="stale",
                attempts=1,
                window_started_at=datetime.now(timezone.utc) - timedelta(minutes=16),
            ))
            session.commit()

        blocked = self.clients[1].post("/api/auth/login", json={
            "email": "unknown@example.com", "password": "wrong-password",
        })
        self.assertEqual(blocked.status_code, 429)

        email_key = scope_key(self.settings.jwt_secret, "login-email", "unknown@example.com")
        with self.apps[0].state.session_factory() as session:
            self.assertIsNone(session.get(AuthRateLimit, email_key))
            self.assertIsNone(session.get(AuthRateLimit, "stale"))
