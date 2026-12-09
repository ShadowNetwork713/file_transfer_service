import json
import time
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidSignature

from app.core.canonical import to_canonical_json
from app.core.hashing import Blake2bHashService
from app.network.peer_protocol import PeerError
from app.network.settings import NetworkSettings
from app.network.transport_state import TransportState

HASHING = Blake2bHashService()


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class PeerAuth:
    def __init__(self, settings: NetworkSettings, state: TransportState):
        self.settings = settings
        self.state = state

    def headers(self, method: str, path: str, body: bytes, *, response_to: str | None = None,
                status: int | None = None) -> dict[str, str]:
        data = {"networkId": "fts-v2", "protocolVersion": 2, "nodeId": self.settings.node_id,
                "timestamp": now_ms(), "bodyHash": HASHING.hash_bytes(body)}
        if response_to is None:
            data.update(method=method.upper(), path=path, nonce=str(uuid4()))
        else:
            data.update(requestNonce=response_to, statusCode=status)
        wire = to_canonical_json(data)
        return {"x-fts-meta": wire, "x-fts-signature": self.settings.private_key.sign(wire.encode()).hex()}

    def verify(self, headers: dict, body: bytes, *, method: str = "", path: str = "",
               expected_node: str | None = None, request_nonce: str | None = None,
               status: int | None = None) -> dict:
        try:
            data = json.loads(headers["x-fts-meta"])
            extra = {"method", "path", "nonce"} if request_nonce is None else {"requestNonce", "statusCode"}
            if type(data) is not dict or set(data) != {"networkId", "protocolVersion", "nodeId", "timestamp", "bodyHash"} | extra:
                raise ValueError()
            node = data["nodeId"]
            if node not in self.settings.peers or node == self.settings.node_id or (expected_node and node != expected_node):
                raise ValueError()
            timestamp = data["timestamp"]
            if type(timestamp) is not int or abs(now_ms() - timestamp) > self.settings.clock_skew_ms:
                raise PeerError("REQUEST_EXPIRED", "Peer timestamp outside allowed window", 401)
            if data["bodyHash"] != HASHING.hash_bytes(body):
                raise ValueError()
            signature = headers["x-fts-signature"]
            if not isinstance(signature, str) or len(signature) != 128 or any(c not in "0123456789abcdef" for c in signature):
                raise ValueError()
            self.settings.public_keys[node].verify(bytes.fromhex(signature), to_canonical_json(data).encode())
            if request_nonce is None:
                if data["method"] != method or data["path"] != path or str(UUID(data["nonce"])) != data["nonce"]:
                    raise ValueError()
            elif data["requestNonce"] != request_nonce or type(data["statusCode"]) is not int or data["statusCode"] != status:
                raise ValueError()
            if request_nonce is None:
                self.state.consume(node, data["nonce"], timestamp + self.settings.clock_skew_ms, now_ms())
            if (data["networkId"] != self.settings.network_id
                    or type(data["protocolVersion"]) is not int
                    or data["protocolVersion"] != self.settings.protocol_version):
                raise PeerError("NETWORK_MISMATCH", "Peer network/protocol mismatch", 401)
            return data
        except PeerError:
            raise
        except (KeyError, ValueError, TypeError, AttributeError, InvalidSignature) as error:
            raise PeerError("PEER_AUTH_FAILED", "Missing or invalid node signature", 401) from error
