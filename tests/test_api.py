import hashlib
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from fastapi.testclient import TestClient
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from sqlalchemy import create_engine, select

    from app.api.config import Settings
    from app.api.database import Base
    from app.api.main import create_app
    from app.api import models  # noqa: F401
    from app.api.models import BlockchainTransaction, Document, RegistrationOutbox
    from app.consensus.service import ConsensusService, NodeConfig
    from app.network.peer_protocol import PeerError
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
        self.consensus_nodes = {}

    def tearDown(self):
        self.client.close()
        for node in self.consensus_nodes.values():
            node.close()
        self.app.state.session_factory.kw["bind"].dispose()
        self.temporary.cleanup()

    def attach_consensus(self, document_id):
        with self.app.state.session_factory() as session:
            record = session.scalar(select(RegistrationOutbox).where(
                RegistrationOutbox.document_id == document_id
            )).payload

        private_keys = {node_id: Ed25519PrivateKey.generate() for node_id in "ABC"}
        public_keys = {
            node_id: key.public_key() for node_id, key in private_keys.items()
        }
        for node_id in "AB":
            self.consensus_nodes[node_id] = ConsensusService(
                NodeConfig(node_id, Path(self.temporary.name) / f"{node_id}.sqlite"),
                private_keys[node_id],
                public_keys,
            )

        leader = self.consensus_nodes["A"]
        follower = self.consensus_nodes["B"]
        self.app.state.fts_services = SimpleNamespace(consensus=leader)
        return leader, follower, record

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

    def test_concurrent_registration_uses_email_unique_constraint(self):
        barrier = threading.Barrier(2)

        def register():
            with TestClient(self.app) as client:
                barrier.wait()
                return client.post("/api/auth/register", json={
                    "name": "Пользователь",
                    "email": "parallel@example.com",
                    "password": "secret-password-123",
                }).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            requests = [executor.submit(register) for _ in range(2)]
            results = [request.result() for request in requests]

        self.assertEqual(sorted(results), [201, 409])

    def test_search_and_pagination_keep_results_private(self):
        _, owner_headers = self.register_and_login("Владелец", "owner@example.com")
        receiver_id, receiver_headers = self.register_and_login(
            "Имя_один", "receiver@example.com"
        )
        _, outsider_headers = self.register_and_login("Имядва", "outsider@example.com")

        document_ids = []
        for filename in ("report_1.txt", "reportA1.txt", "100%.txt"):
            response = self.client.post(
                "/api/documents",
                headers=owner_headers,
                files={"file": (filename, b"content")},
            )
            self.assertEqual(response.status_code, 201)
            document_ids.append(response.json()["id"])

        first_page = self.client.get(
            "/api/documents?page=1&pageSize=2", headers=owner_headers
        ).json()
        second_page = self.client.get(
            "/api/documents?page=2&pageSize=2", headers=owner_headers
        ).json()
        self.assertEqual((first_page["total"], first_page["pageSize"]), (3, 2))
        self.assertEqual(len(first_page["items"]), 2)
        self.assertEqual(len(second_page["items"]), 1)
        self.assertEqual(
            {item["id"] for item in first_page["items"] + second_page["items"]},
            set(document_ids),
        )
        self.assertEqual(self.client.get(
            "/api/documents?q=%25", headers=owner_headers
        ).json()["total"], 1)
        self.assertEqual(self.client.get(
            "/api/documents?q=_", headers=owner_headers
        ).json()["total"], 1)
        self.assertEqual(self.client.get(
            "/api/documents", headers=outsider_headers
        ).json()["total"], 0)

        users = self.client.get(
            "/api/users/search?q=_&pageSize=1", headers=owner_headers
        ).json()
        self.assertEqual((users["total"], users["pageSize"]), (1, 1))
        self.assertEqual(users["items"][0]["id"], receiver_id)

        self.assertEqual(self.client.post(
            f"/api/documents/{document_ids[0]}/share",
            headers=owner_headers,
            json={"receiverId": receiver_id},
        ).status_code, 200)
        self.assertEqual(self.client.get(
            "/api/documents/outgoing", headers=owner_headers
        ).json()["total"], 1)
        self.assertEqual(self.client.get(
            "/api/documents/incoming", headers=receiver_headers
        ).json()["total"], 1)

        with self.app.state.session_factory() as session:
            for index, document_id in enumerate(document_ids):
                session.get(Document, document_id).created_at = datetime(
                    2026, 1, index + 1, tzinfo=timezone.utc
                )
            transaction = session.scalar(select(BlockchainTransaction).where(
                BlockchainTransaction.document_id == document_ids[0]
            ))
            transaction.status = "CONFIRMED"
            session.commit()
        filtered = self.client.get(
            "/api/documents?registrationStatus=CONFIRMED&dateFrom=2026-01-01"
            "&dateTo=2026-01-01", headers=owner_headers
        ).json()
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["items"][0]["id"], document_ids[0])
        invalid_range = self.client.get(
            "/api/documents?dateFrom=2026-02-01&dateTo=2026-01-01",
            headers=owner_headers,
        )
        self.assertEqual(invalid_range.status_code, 422)
        self.assertEqual(invalid_range.json()["code"], "INVALID_DATE_RANGE")

    def test_concurrent_share_creates_one_permission_and_notification(self):
        _, owner_headers = self.register_and_login("Владелец", "owner@example.com")
        receiver_id, receiver_headers = self.register_and_login(
            "Получатель", "receiver@example.com"
        )
        document = self.client.post(
            "/api/documents", headers=owner_headers,
            files={"file": ("photo.jpg", b"content")},
        ).json()
        barrier = threading.Barrier(2)

        def share():
            with TestClient(self.app) as client:
                barrier.wait()
                return client.post(
                    f"/api/documents/{document['id']}/share",
                    headers=owner_headers,
                    json={"receiverId": receiver_id},
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            requests = [executor.submit(share) for _ in range(2)]
            results = [request.result() for request in requests]

        self.assertEqual(results, [200, 200])
        self.assertEqual(self.client.get(
            "/api/documents/incoming", headers=receiver_headers
        ).json()["total"], 1)
        self.assertEqual(len(self.client.get(
            "/api/notifications", headers=receiver_headers
        ).json()["items"]), 1)

    def test_delete_rename_error_keeps_document_active(self):
        _, headers = self.register_and_login("Владелец", "owner@example.com")
        document = self.client.post(
            "/api/documents", headers=headers,
            files={"file": ("photo.jpg", b"content")},
        ).json()

        with (
            patch.object(Path, "replace", side_effect=OSError("storage offline")),
            patch("app.api.main.logger"),
        ):
            response = self.client.delete(
                f"/api/documents/{document['id']}", headers=headers
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "FILE_UNAVAILABLE")
        self.assertEqual(self.client.get(
            f"/api/documents/{document['id']}", headers=headers
        ).json()["status"], "ACTIVE")
        self.assertEqual(self.client.get(
            f"/api/documents/{document['id']}/download", headers=headers
        ).content, b"content")

    def test_delete_cleanup_error_can_be_retried(self):
        _, headers = self.register_and_login("Владелец", "owner@example.com")
        document = self.client.post(
            "/api/documents", headers=headers,
            files={"file": ("photo.jpg", b"content")},
        ).json()
        from app.api.models import Document

        with self.app.state.session_factory() as session:
            storage_key = session.get(Document, document["id"]).storage_key
        removed_path = Path(self.temporary.name) / "files" / f".deleted-{storage_key}"

        with (
            patch.object(Path, "unlink", side_effect=OSError("cleanup offline")),
            patch("app.api.main.logger"),
        ):
            response = self.client.delete(
                f"/api/documents/{document['id']}", headers=headers
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(removed_path.exists())
        self.assertEqual(self.client.delete(
            f"/api/documents/{document['id']}", headers=headers
        ).status_code, 200)
        self.assertFalse(removed_path.exists())

    def test_verify_rejects_large_file_and_unauthorized_access(self):
        _, owner_headers = self.register_and_login("Владелец", "owner@example.com")
        _, outsider_headers = self.register_and_login("Другой", "other@example.com")
        document = self.client.post(
            "/api/documents", headers=owner_headers,
            files={"file": ("..\\photo.jpg", b"content")},
        ).json()
        self.assertEqual(document["name"], "photo.jpg")
        endpoint = f"/api/documents/{document['id']}/verify"
        self.assertEqual(self.client.post(
            endpoint, headers=outsider_headers,
            files={"file": ("photo.jpg", b"content")},
        ).status_code, 404)
        self.assertEqual(self.client.post(
            endpoint, headers=owner_headers,
            files={"file": ("photo.jpg", b"x" * 1025)},
        ).status_code, 413)

    def test_confirmed_proof_verifies_bytes_and_download(self):
        _, headers = self.register_and_login("Владелец", "owner@example.com")
        content = b"original bytes"
        document = self.client.post(
            "/api/documents", headers=headers,
            files={"file": ("photo.jpg", content)},
        ).json()
        endpoint = f"/api/documents/{document['id']}"
        leader, follower, record = self.attach_consensus(document["id"])

        pending = self.client.post(
            f"{endpoint}/verify", headers=headers,
            files={"file": ("photo.jpg", content)},
        ).json()
        self.assertEqual(pending["status"], "NOT_CONFIRMED")

        leader.submit_record(record)
        proposed = self.client.post(
            f"{endpoint}/verify", headers=headers,
            files={"file": ("photo.jpg", content)},
        ).json()
        self.assertEqual(proposed["status"], "NOT_CONFIRMED")
        proposal = leader.propose_pending()
        vote = follower.accept_proposal(proposal.to_dict())
        committed = leader.accept_vote(vote.to_dict())

        before_reconciliation = self.client.post(
            f"{endpoint}/verify", headers=headers,
            files={"file": ("photo.jpg", content)},
        ).json()
        self.assertEqual(before_reconciliation["status"], "VALID")

        with self.app.state.session_factory() as session:
            transaction = session.scalar(select(BlockchainTransaction).where(
                BlockchainTransaction.document_id == document["id"]
            ))
            transaction.status = "CONFIRMED"
            transaction.block_index = committed.committed.block.index
            transaction.block_hash = committed.committed.block.hash
            session.commit()

        valid = self.client.post(
            f"{endpoint}/verify", headers=headers,
            files={"file": ("photo.jpg", content)},
        ).json()
        self.assertEqual(valid["status"], "VALID")
        self.assertEqual(valid["registeredHash"], document["fileHash"])
        self.assertEqual(valid["blockIndex"], 1)
        self.assertEqual(valid["recordHash"], record["recordHash"])

        altered = self.client.post(
            f"{endpoint}/verify", headers=headers,
            files={"file": ("photo.jpg", content + b"! ")},
        ).json()
        self.assertEqual(altered["status"], "INVALID")
        self.assertEqual(self.client.get(
            f"{endpoint}/download", headers=headers
        ).content, content)

        self.app.state.fts_services.state = SimpleNamespace(halted=True)
        halted = self.client.post(
            f"{endpoint}/verify", headers=headers,
            files={"file": ("photo.jpg", content)},
        )
        self.assertEqual(halted.status_code, 503)
        self.assertEqual(halted.json()["code"], "NETWORK_HALTED")
        self.app.state.fts_services.state = SimpleNamespace(halted=False)

        with self.app.state.session_factory() as session:
            storage_key = session.get(Document, document["id"]).storage_key
        stored_path = Path(self.temporary.name) / "files" / storage_key
        stored_path.write_bytes(content + b"!")
        corrupted = self.client.get(f"{endpoint}/download", headers=headers)
        self.assertEqual(corrupted.status_code, 409)
        self.assertEqual(corrupted.json()["code"], "FILE_CORRUPTED")
        stored_path.write_bytes(content)

        with closing(sqlite3.connect(Path(self.temporary.name) / "A.sqlite")) as connection:
            with connection:
                connection.execute("UPDATE certificates SET payload='{}' WHERE height=1")

        invalid_chain = self.client.post(
            f"{endpoint}/verify", headers=headers,
            files={"file": ("photo.jpg", content)},
        ).json()
        self.assertEqual(invalid_chain["status"], "CHAIN_INVALID")
        blocked_download = self.client.get(f"{endpoint}/download", headers=headers)
        self.assertEqual(blocked_download.status_code, 409)
        self.assertEqual(blocked_download.json()["code"], "CHAIN_INVALID")

    def test_confirmed_database_status_without_proof_is_not_valid(self):
        _, headers = self.register_and_login("Владелец", "owner@example.com")
        document = self.client.post(
            "/api/documents", headers=headers,
            files={"file": ("photo.jpg", b"content")},
        ).json()
        with self.app.state.session_factory() as session:
            transaction = session.scalar(select(BlockchainTransaction).where(
                BlockchainTransaction.document_id == document["id"]
            ))
            transaction.status = "CONFIRMED"
            session.commit()

        endpoint = f"/api/documents/{document['id']}"
        verification = self.client.post(
            f"{endpoint}/verify", headers=headers,
            files={"file": ("photo.jpg", b"content")},
        ).json()
        self.assertEqual(verification["status"], "NOT_CONFIRMED")
        unavailable = self.client.get(f"{endpoint}/download", headers=headers)
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(unavailable.json()["code"], "PROOF_UNAVAILABLE")

    def test_admin_role_and_user_management_use_current_database_role(self):
        admin_id, admin_headers = self.register_and_login("Админ", "admin@example.com")
        user_id, user_headers = self.register_and_login("Пользователь", "user@example.com")
        endpoints = (
            "/api/admin/users",
            "/api/admin/logs",
            "/api/admin/nodes",
            "/api/admin/consensus",
            "/api/admin/blocks",
            "/api/admin/blocks/0",
        )
        for endpoint in endpoints:
            self.assertEqual(self.client.get(endpoint, headers=admin_headers).status_code, 403)

        with self.app.state.session_factory() as session:
            session.get(models.User, admin_id).role = "admin"
            session.commit()

        users = self.client.get(
            "/api/admin/users?q=user%40example.com&pageSize=1", headers=admin_headers
        ).json()
        self.assertEqual((users["total"], users["pageSize"]), (1, 1))
        self.assertEqual(users["items"][0]["id"], user_id)
        self.assertEqual(self.client.get(
            "/api/admin/users", headers=user_headers
        ).status_code, 403)
        self.assertEqual(self.client.patch(
            f"/api/admin/users/{admin_id}/active", headers=user_headers,
            json={"active": False},
        ).status_code, 403)
        self.assertEqual(self.client.patch(
            f"/api/admin/users/{admin_id}/active", headers=admin_headers,
            json={"active": False},
        ).status_code, 409)
        blocked = self.client.patch(
            f"/api/admin/users/{user_id}/active", headers=admin_headers,
            json={"active": False},
        )
        self.assertEqual(blocked.status_code, 200)
        self.assertFalse(blocked.json()["active"])
        self.assertEqual(self.client.get(
            "/api/users/me", headers=user_headers
        ).status_code, 401)
        self.assertEqual(self.client.get(
            "/api/admin/logs?action=USER_BLOCK", headers=admin_headers
        ).json()["total"], 1)
        self.assertEqual(self.client.get(
            "/api/admin/users?active=false", headers=admin_headers
        ).json()["total"], 1)
        self.assertTrue(self.client.patch(
            f"/api/admin/users/{user_id}/active", headers=admin_headers,
            json={"active": True},
        ).json()["active"])

        with self.app.state.session_factory() as session:
            session.get(models.User, admin_id).role = "user"
            session.commit()
        self.assertEqual(self.client.get(
            "/api/admin/users", headers=admin_headers
        ).status_code, 403)

    def test_admin_chain_and_signed_peer_status(self):
        admin_id, headers = self.register_and_login("Админ", "admin@example.com")
        document = self.client.post(
            "/api/documents", headers=headers,
            files={"file": ("photo.jpg", b"content")},
        ).json()
        with self.app.state.session_factory() as session:
            session.get(models.User, admin_id).role = "admin"
            session.commit()
        leader, follower, record = self.attach_consensus(document["id"])
        leader.submit_record(record)
        proposal = leader.propose_pending()
        vote = follower.accept_proposal(proposal.to_dict())
        leader.accept_vote(vote.to_dict())

        self.app.state.fts_services.settings = SimpleNamespace(
            node_id="A", peers={"A": "http://a", "B": "http://b", "C": "http://c"},
            http_timeout=5,
        )
        self.app.state.fts_services.auth = object()
        self.app.state.fts_services.state = SimpleNamespace(halted=False)
        local_status = leader.get_status()
        peer_client = SimpleNamespace(
            status=AsyncMock(side_effect=[replace(local_status, node_id="B"),
                                          PeerError("PEER_UNAVAILABLE", "offline", 503)]),
            close=AsyncMock(),
        )
        with patch("app.api.main.PeerClient", return_value=peer_client):
            nodes = self.client.get("/api/admin/nodes", headers=headers).json()["items"]
        self.assertEqual([node["nodeId"] for node in nodes], ["A", "B", "C"])
        self.assertTrue(nodes[0]["online"])
        self.assertTrue(nodes[1]["online"])
        self.assertEqual(nodes[2]["errorCode"], "PEER_UNAVAILABLE")
        peer_client.close.assert_awaited_once()

        consensus = self.client.get("/api/admin/consensus", headers=headers).json()
        self.assertEqual(consensus["node"]["height"], 1)
        self.assertTrue(consensus["node"]["chainValid"])
        blocks = self.client.get(
            "/api/admin/blocks?pageSize=1", headers=headers
        ).json()
        self.assertEqual((blocks["total"], blocks["items"][0]["index"]), (2, 1))
        self.assertEqual(blocks["items"][0]["voteNodeIds"], ["A", "B"])
        self.assertEqual(self.client.get(
            "/api/admin/blocks?page=2&pageSize=1", headers=headers
        ).json()["items"][0]["index"], 0)
        detail = self.client.get("/api/admin/blocks/1", headers=headers).json()
        self.assertEqual(detail["block"]["records"][0]["documentId"], document["id"])
        self.assertEqual(len(detail["certificate"]["votes"]), 2)
        self.assertEqual(self.client.get(
            "/api/admin/blocks/2", headers=headers
        ).status_code, 404)
