import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from app.consensus.contracts import MIN_PEER_BODY_BYTES
from app.consensus.crypto import NodeSigner


@dataclass(frozen=True)
class NetworkSettings:
    node_id: str
    peers: Mapping[str, str]
    sqlite_path: Path
    private_key: Ed25519PrivateKey = field(repr=False)
    public_keys: Mapping[str, Ed25519PublicKey] = field(repr=False)
    network_id: str = "fts-v2"
    protocol_version: int = 2
    leader_id: str = "A"
    http_timeout: float = 5
    sync_interval: float = 3
    outbox_interval: float = 1
    consensus_interval: float = 1
    reconciliation_interval: float = 5
    lease_seconds: float = 60
    clock_skew_ms: int = 30_000
    retries: int = 2
    retry_backoff: float = 0.2
    max_body_bytes: int = 4 * 1024 * 1024

    def __post_init__(self) -> None:
        if self.node_id not in "ABC" or len(self.node_id) != 1:
            raise ValueError("NODE_ID must be A, B or C")
        if (self.network_id, self.protocol_version, self.leader_id) != ("fts-v2", 2, "A") or type(self.protocol_version) is not int:
            raise ValueError("Expected fts-v2, protocol 2, leader A")
        if set(self.peers) != set("ABC") or len(set(self.peers.values())) != 3:
            raise ValueError("PEERS must map exactly A/B/C to distinct fixed URLs")
        for url in self.peers.values():
            parsed = urlsplit(url)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname
                    or parsed.username or parsed.password or parsed.path not in ("", "/")
                    or parsed.query or parsed.fragment):
                raise ValueError("Peer URLs must be absolute HTTP(S) base URLs without credentials")
            if parsed.port == 0:
                raise ValueError("Invalid peer port")
        for name in ("http_timeout", "sync_interval", "outbox_interval", "consensus_interval",
                     "reconciliation_interval", "lease_seconds", "retry_backoff"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if type(self.retries) is not int or not 0 <= self.retries <= 8:
            raise ValueError("PEER_RETRIES must be between 0 and 8")
        if type(self.clock_skew_ms) is not int or not 1 <= self.clock_skew_ms <= 300_000:
            raise ValueError("PEER_CLOCK_SKEW_MS must be between 1 and 300000")
        if type(self.max_body_bytes) is not int or self.max_body_bytes < MIN_PEER_BODY_BYTES:
            raise ValueError(f"PEER_MAX_BODY_BYTES must be at least {MIN_PEER_BODY_BYTES}")
        NodeSigner(self.node_id, self.private_key, self.public_keys)
        object.__setattr__(self, "peers", MappingProxyType({n: u.rstrip("/") for n, u in self.peers.items()}))
        object.__setattr__(self, "public_keys", MappingProxyType(dict(self.public_keys)))
        object.__setattr__(self, "sqlite_path", Path(self.sqlite_path))
        if self.sqlite_path.name in ("transport.sqlite", ".node.lock"):
            raise ValueError("CHAIN_SQLITE_PATH collides with reserved network state files")


def load_network_settings(env: Mapping[str, str] | None = None) -> NetworkSettings:
    env = os.environ if env is None else env
    try:
        private = Ed25519PrivateKey.from_private_bytes(Path(env["NODE_PRIVATE_KEY_PATH"]).read_bytes())
        public = {node: Ed25519PublicKey.from_public_bytes(Path(path).read_bytes())
                  for node, path in json.loads(env["TRUSTED_PUBLIC_KEYS"]).items()}
        values = {name: float(env[var]) for name, var in {
            "http_timeout": "PEER_HTTP_TIMEOUT", "sync_interval": "SYNC_INTERVAL",
            "outbox_interval": "OUTBOX_INTERVAL", "consensus_interval": "CONSENSUS_INTERVAL",
            "reconciliation_interval": "RECONCILIATION_INTERVAL", "lease_seconds": "OUTBOX_LEASE_SECONDS",
            "retry_backoff": "PEER_RETRY_BACKOFF",
        }.items() if var in env}
        values.update({name: int(env[var]) for name, var in {
            "retries": "PEER_RETRIES", "clock_skew_ms": "PEER_CLOCK_SKEW_MS",
            "max_body_bytes": "PEER_MAX_BODY_BYTES",
        }.items() if var in env})
        return NetworkSettings(env["NODE_ID"], json.loads(env["PEERS"]), Path(env["CHAIN_SQLITE_PATH"]),
            private, public, env.get("NETWORK_ID", "fts-v2"), int(env.get("PROTOCOL_VERSION", "2")),
            env.get("LEADER_ID", "A"), **values)
    except (KeyError, TypeError, ValueError, AttributeError, OSError) as error:
        raise ValueError("Invalid network configuration: check node, peers, key paths and numeric settings") from error
