import hashlib
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine

    from app.api.config import Settings
    from app.api.database import Base
    from app.api.main import create_app
    from app.api import models  # noqa: F401
except ModuleNotFoundError:
    TestClient = None


@unittest.skipIf(TestClient is None, "Для API-тестов требуются зависимости проекта")
class ApiFlowTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        database_url = f"sqlite:///{(root / 'business.db').as_posix()}"
        settings = Settings(
            database_url=database_url,
            jwt_secret="test-secret-with-more-than-thirty-two-characters",
            jwt_ttl_seconds=3600,
            cors_origins=("http://localhost:3000",),
            file_storage_path=root / "files",
            max_upload_bytes=1024,
        )
        schema_engine = create_engine(database_url)
        Base.metadata.create_all(schema_engine)
        schema_engine.dispose()
        self.app = create_app(settings)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self.app.state.session_factory.kw["bind"].dispose()
        self.temporary.cleanup()

    def register_and_login(self, name, email):
        password = "secret-password-123"
        result = self.client.post("/api/auth/register", json={
            "name": name, "email": email, "password": password
        })
        self.assertEqual(result.status_code, 201)
        token = self.client.post("/api/auth/login", json={
            "email": email, "password": password
        }).json()["accessToken"]
        return result.json()["id"], {"Authorization": f"Bearer {token}"}

    def test_upload_share_and_access(self):
        _, owner_headers = self.register_and_login("Владелец", "owner@example.com")
        receiver_id, receiver_headers = self.register_and_login("Получатель", "receiver@example.com")
        _, outsider_headers = self.register_and_login("Посторонний", "other@example.com")
        content = b"photo bytes\x00\x01"

        response = self.client.post(
            "/api/documents",
            headers=owner_headers,
            files={"file": ("../photo.jpg", content, "image/jpeg")},
        )
        self.assertEqual(response.status_code, 201)
        document = response.json()
        self.assertEqual(document["name"], "photo.jpg")
        self.assertEqual(document["registrationStatus"], "PENDING")
        self.assertEqual(document["fileHash"], hashlib.blake2b(content, digest_size=32).hexdigest())
        document_id = document["id"]

        self.assertEqual(self.client.get(
            f"/api/documents/{document_id}", headers=outsider_headers
        ).status_code, 404)
        self.assertEqual(self.client.get(
            f"/api/documents/{document_id}/download", headers=outsider_headers
        ).status_code, 404)
        self.assertEqual(self.client.post(
            f"/api/documents/{document_id}/share",
            headers=owner_headers,
            json={"receiverId": receiver_id},
        ).status_code, 200)
        self.assertEqual(self.client.post(
            f"/api/documents/{document_id}/share",
            headers=owner_headers,
            json={"receiverId": receiver_id},
        ).status_code, 200)
        self.assertEqual(len(self.client.get(
            "/api/notifications", headers=receiver_headers
        ).json()["items"]), 1)
        self.assertEqual(self.client.get(
            "/api/documents/incoming", headers=receiver_headers
        ).json()["total"], 1)
        self.assertEqual(self.client.get(
            f"/api/documents/{document_id}/download", headers=receiver_headers
        ).content, content)
        self.assertEqual(self.client.post(
            f"/api/documents/{document_id}/received", headers=receiver_headers
        ).status_code, 200)
        verification = self.client.post(
            f"/api/documents/{document_id}/verify", headers=receiver_headers,
            files={"file": ("photo.jpg", content)},
        )
        self.assertEqual(verification.json()["status"], "NOT_CONFIRMED")
        self.assertEqual(self.client.delete(
            f"/api/documents/{document_id}", headers=owner_headers
        ).status_code, 200)
        self.assertEqual(self.client.get(
            f"/api/documents/{document_id}/download", headers=receiver_headers
        ).status_code, 404)

    def test_upload_limit_and_duplicate_email(self):
        _, owner_headers = self.register_and_login("Первый", "same@example.com")
        duplicate = self.client.post("/api/auth/register", json={
            "name": "Второй", "email": "SAME@example.com", "password": "secret-password-123"
        })
        self.assertEqual(duplicate.status_code, 409)
        too_large = self.client.post(
            "/api/documents", headers=owner_headers,
            files={"file": ("big.bin", b"x" * 1025)},
        )
        self.assertEqual(too_large.status_code, 413)
        self.assertEqual(self.client.get(
            "/api/documents", headers=owner_headers
        ).json()["total"], 0)

    def test_blocked_user_cannot_use_existing_token(self):
        user_id, headers = self.register_and_login("Аккаунт", "blocked@example.com")
        with self.app.state.session_factory() as session:
            from app.api.models import User

            session.get(User, user_id).is_active = False
            session.commit()
        self.assertEqual(self.client.get(
            "/api/users/me", headers=headers
        ).status_code, 401)
