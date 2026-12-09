import asyncio
import json
import logging
from dataclasses import dataclass, field, replace
from typing import Callable
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from app.consensus.contracts import MAX_RECORDS_PER_BLOCK, ConsensusError, ConsensusServiceProtocol
from app.core.canonical import to_canonical_json
from app.network.peer_auth import PeerAuth
from app.network.peer_protocol import PeerError
from app.network.settings import NetworkSettings
from app.network.transport_state import TransportState

logger = logging.getLogger(__name__)


@dataclass
class NetworkServices:
    settings: NetworkSettings
    consensus: ConsensusServiceProtocol
    auth: PeerAuth
    state: TransportState
    operation_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def mutate(self, operation, *args):
        async with self.operation_lock:
            self.state.ensure_running()
            try:
                return await run_in_threadpool(operation, *args)
            except ConsensusError as error:
                if error.verified_conflict or error.code == "CHAIN_INVALID":
                    self.state.stop(str(error.code))
                    logger.error("network_halted nodeId=%s code=%s", self.settings.node_id, error.code)
                raise


class PeerSecurityMiddleware:
    def __init__(self, app, provider: Callable[[], NetworkServices]):
        self.app = app
        self.provider = provider

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/internal"):
            return await self.app(scope, receive, send)
        services = self.provider()
        headers = {key.decode().lower(): value.decode() for key, value in scope["headers"]}
        nonce = None
        try:
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body.extend(message.get("body", b""))
                if len(body) > services.settings.max_body_bytes:
                    raise PeerError("BODY_TOO_LARGE", "Request exceeds configured limit", 413)
                if not message.get("more_body"):
                    break
            if scope.get("query_string"):
                raise PeerError("BAD_REQUEST", "Internal API does not accept query parameters", 400)
            meta = await run_in_threadpool(services.auth.verify, headers, bytes(body),
                                           method=scope["method"], path=scope["path"])
            nonce = meta["nonce"]
            scope["fts_peer"] = meta["nodeId"]
            if scope["method"] != "GET":
                services.state.ensure_running()
            delivered = False

            async def replay_body():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await receive()

            messages = []

            async def capture(message):
                messages.append(message)

            await self.app(scope, replay_body, capture)
            start = next(m for m in messages if m["type"] == "http.response.start")
            raw = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
            if start["status"] >= 400:
                try:
                    value = json.loads(raw)
                    standard = type(value) is dict and "code" in value and "message" in value
                except (ValueError, UnicodeDecodeError):
                    standard = False
                if not standard:
                    code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 422: "BAD_REQUEST"}.get(start["status"], "INTERNAL_ERROR")
                    normalized = JSONResponse({"code": code, "message": "Internal route rejected request"}, status_code=start["status"])
                    raw = normalized.body
                    start["headers"] = [(k, v) for k, v in start["headers"] if k.lower() not in (b"content-length", b"content-type")]
                    start["headers"].extend(normalized.raw_headers)
                    messages = [start, {"type": "http.response.body", "body": raw}]
            signature = services.auth.headers("", "", raw, response_to=nonce, status=start["status"])
            start["headers"].extend((key.encode(), value.encode()) for key, value in signature.items())
            for message in messages:
                await send(message)
        except (PeerError, ConsensusError) as error:
            if isinstance(error, ConsensusError):
                status = 503 if error.code == "STORAGE_ERROR" else 400 if error.code == "BAD_FORMAT" else 409
            else:
                status = error.status
            response = JSONResponse(error.to_dict(), status_code=status)
            if nonce is None:
                try:
                    candidate = json.loads(headers.get("x-fts-meta", "{}"))["nonce"]
                    if type(candidate) is str and str(UUID(candidate)) == candidate:
                        nonce = candidate
                except (KeyError, ValueError, TypeError):
                    pass
            if nonce:
                response.headers.update(services.auth.headers("", "", response.body, response_to=nonce, status=status))
            await response(scope, receive, send)
        except Exception as error:
            logger.error("peer_operation_error nodeId=%s code=%s", services.settings.node_id, type(error).__name__)
            response = JSONResponse({"code": "INTERNAL_ERROR", "message": "Internal peer operation failed"}, status_code=500)
            if nonce:
                response.headers.update(services.auth.headers("", "", response.body, response_to=nonce, status=500))
            await response(scope, receive, send)


def install_internal_routes(app: FastAPI, services: NetworkServices | Callable[[], NetworkServices]) -> None:
    if getattr(app.state, "fts_internal_installed", False):
        raise RuntimeError("Internal routes already installed")
    provider = services if callable(services) else lambda: services
    router = APIRouter(prefix="/internal")

    async def payload(request: Request) -> dict:
        try:
            value = json.loads(await request.body())
            if type(value) is not dict:
                raise ValueError()
            return value
        except (ValueError, UnicodeDecodeError) as error:
            raise PeerError("BAD_JSON", "Expected JSON object", 400) from error

    @router.get("/status")
    async def status():
        service = provider()
        result = await run_in_threadpool(service.consensus.get_status)
        result = replace(result, pending_records=result.pending_records[:MAX_RECORDS_PER_BLOCK],
                         validation=replace(result.validation, issues=result.validation.issues[:100]))
        data = result.to_dict()
        while len(to_canonical_json(data).encode("utf-8")) > service.settings.max_body_bytes:
            if result.pending_records:
                result = replace(result, pending_records=result.pending_records[:len(result.pending_records) // 2])
            elif len(result.validation.issues) > 1:
                result = replace(result, validation=replace(result.validation, issues=result.validation.issues[:1]))
            else:
                raise PeerError("BODY_TOO_LARGE", "Status exceeds configured limit; check saved proposal", 413)
            data = result.to_dict()
        return data

    @router.get("/blocks/{index}")
    async def block(index: str):
        if not index.isascii() or not index.isdecimal() or len(index) > 19:
            raise PeerError("BAD_INDEX", "Expected a nonnegative block index", 400)
        result = await run_in_threadpool(provider().consensus.get_committed_block, int(index))
        if result is None:
            raise PeerError("BLOCK_NOT_FOUND", "Committed block not found", 404)
        return result.to_dict()

    @router.post("/records")
    async def records(request: Request):
        service = provider()
        if service.settings.node_id != "A":
            raise PeerError("NOT_LEADER", "Records must be delivered to A", 409)
        result = await service.mutate(service.consensus.submit_record, await payload(request))
        logger.info("record_accepted nodeId=A recordHash=%s", result.record.record_hash)
        return result.to_dict()

    @router.post("/consensus/propose")
    async def propose(request: Request):
        service = provider()
        if request.scope["fts_peer"] != "A" or service.settings.node_id == "A":
            raise PeerError("NOT_LEADER", "Only A may send proposals to followers", 403)
        return (await service.mutate(service.consensus.accept_proposal, await payload(request))).to_dict()

    @router.post("/consensus/commit")
    async def commit(request: Request):
        data = await payload(request)
        if set(data) != {"block", "certificate"}:
            raise PeerError("BAD_REQUEST", "Expected block and certificate", 400)
        # Any configured peer may relay a certificate; consensus verifies every vote.
        service = provider()
        return (await service.mutate(service.consensus.accept_commit, data["block"], data["certificate"])).to_dict()

    app.include_router(router)
    app.add_middleware(PeerSecurityMiddleware, provider=provider)
    app.state.fts_internal_installed = True
