import asyncio
import json
import logging
from typing import Any

import httpx

from app.consensus.contracts import CommitResult, CommittedBlock, ConsensusError, NodeStatus, Proposal, RegistrationResult, Vote
from app.core.canonical import to_canonical_json
from app.core.record import Record
from app.network.peer_auth import PeerAuth
from app.network.peer_protocol import PeerError
from app.network.settings import NetworkSettings

logger = logging.getLogger(__name__)


class PeerClient:
    def __init__(self, settings: NetworkSettings, auth: PeerAuth, *, transport=None,
                 timeout: float | None = None, retries: int | None = None):
        self.settings = settings
        self.auth = auth
        self._retries = settings.retries if retries is None else retries
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(settings.http_timeout if timeout is None else timeout),
            follow_redirects=False, trust_env=False, transport=transport)

    async def close(self) -> None:
        await self._client.aclose()

    async def _request(self, node: str, method: str, path: str, value: Any = None) -> dict:
        if node not in self.settings.peers or node == self.settings.node_id:
            raise PeerError("UNKNOWN_PEER", "Destination is not a configured remote peer", 400)
        body = b"" if value is None else to_canonical_json(value.to_dict() if hasattr(value, "to_dict") else value).encode()
        if len(body) > self.settings.max_body_bytes:
            raise PeerError("BODY_TOO_LARGE", "Peer request exceeds configured limit", 413)
        for attempt in range(self._retries + 1):
            headers = self.auth.headers(method, path, body)
            headers["content-type"] = "application/json"
            nonce = json.loads(headers["x-fts-meta"])["nonce"]
            try:
                async with self._client.stream(method, self.settings.peers[node] + path,
                                                content=body, headers=headers) as response:
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > self.settings.max_body_bytes:
                            raise PeerError("PEER_BAD_RESPONSE", "Peer response exceeds configured limit", 502)
                    self.auth.verify(response.headers, bytes(raw), expected_node=node,
                                     request_nonce=nonce, status=response.status_code)
                    try:
                        data = json.loads(raw)
                    except (ValueError, UnicodeDecodeError) as error:
                        raise PeerError("PEER_BAD_RESPONSE", "Peer returned invalid JSON", 502) from error
                    if type(data) is not dict:
                        raise PeerError("PEER_BAD_RESPONSE", "Peer returned a non-object", 502)
                    if response.status_code != 200:
                        raise PeerError(str(data.get("code", "PEER_HTTP_ERROR")), "Peer rejected request",
                            response.status_code, temporary=response.status_code in (408, 429, 500, 502, 503, 504))
                    return data
            except httpx.TransportError as error:
                failure = PeerError("PEER_UNAVAILABLE", "Peer request failed or timed out", 503, temporary=True)
                failure.__cause__ = error
            except PeerError as error:
                failure = error
            if not failure.temporary or attempt == self._retries:
                raise failure
            logger.warning("peer_retry nodeId=%s peer=%s code=%s attempt=%s",
                           self.settings.node_id, node, failure.code, attempt + 1)
            await asyncio.sleep(min(self.settings.retry_backoff * 2**attempt, 5))
        raise AssertionError("Unreachable retry state")

    @staticmethod
    def _decode(kind, value):
        try:
            return kind.from_dict(value)
        except ConsensusError as error:
            raise PeerError("PEER_BAD_RESPONSE", "Peer DTO failed validation", 502) from error

    async def status(self, node: str) -> NodeStatus:
        status = self._decode(NodeStatus, await self._request(node, "GET", "/internal/status"))
        if (status.node_id != node or status.network_id != "fts-v2" or status.protocol_version != 2
                or status.leader_id != "A" or type(status.height) is not int or status.height < 0):
            raise PeerError("NETWORK_MISMATCH", "Peer identity/network/status differs from configuration")
        return status

    async def block(self, node: str, index: int) -> CommittedBlock:
        value = self._decode(CommittedBlock, await self._request(node, "GET", f"/internal/blocks/{index}"))
        if value.block.index != index or (index > 0 and value.certificate is None):
            raise PeerError("PEER_BAD_RESPONSE", "Peer returned an unexpected block or missing certificate", 502)
        return value

    async def submit_record(self, record: Record) -> RegistrationResult:
        result = self._decode(RegistrationResult, await self._request("A", "POST", "/internal/records", record))
        if result.record != record:
            raise PeerError("PEER_BAD_RESPONSE", "Leader response refers to another record", 502)
        return result

    async def propose(self, node: str, proposal: Proposal) -> Vote:
        vote = self._decode(Vote, await self._request(node, "POST", "/internal/consensus/propose", proposal))
        if vote.node_id != node:
            raise PeerError("PEER_BAD_RESPONSE", "Vote identity differs from peer", 502)
        return vote

    async def commit(self, node: str, committed: CommittedBlock) -> CommitResult:
        return self._decode(CommitResult, await self._request(node, "POST", "/internal/consensus/commit", committed))
