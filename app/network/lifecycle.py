import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.consensus.service import ConsensusService, NodeConfig
from app.network.coordinator import Coordinator
from app.network.instance import lock_data_directory
from app.network.peer_auth import PeerAuth
from app.network.peer_client import PeerClient
from app.network.routes import NetworkServices
from app.network.settings import NetworkSettings
from app.network.transport_state import TransportState
from app.workers.outbox import OutboxRepository, OutboxWorker
from app.workers.reconciliation import Reconciler

logger = logging.getLogger(__name__)


class WorkerGroup:
    def __init__(self, services, client, repository):
        self.services = services
        self.coordinator = Coordinator(services, client)
        self.outbox = OutboxWorker(repository, self.coordinator)
        self.reconciliation = Reconciler(repository, services.consensus)
        self._tasks = []
        self._stop = asyncio.Event()

    async def _periodic(self, name, interval, operation):
        while not self._stop.is_set():
            try:
                if not self.services.state.halted:
                    await operation()
            except Exception as error:
                logger.error("worker_error nodeId=%s worker=%s code=%s",
                    self.services.settings.node_id, name, getattr(error, "code", type(error).__name__))
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except TimeoutError:
                pass

    async def start(self):
        if self._tasks:
            raise RuntimeError("Workers already running")
        await self.coordinator.synchronize()
        settings = self.services.settings
        operations = [("sync", settings.sync_interval, self.coordinator.synchronize),
            ("outbox", settings.outbox_interval, self.outbox.step),
            ("reconciliation", settings.reconciliation_interval, self.reconciliation.step)]
        if settings.node_id == "A":
            operations.append(("consensus", settings.consensus_interval, self.coordinator.propose_once))
        self._tasks = [asyncio.create_task(self._periodic(*args), name=f"fts-{args[0]}") for args in operations]

    async def close(self):
        self._stop.set()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()


def network_lifespan(settings: NetworkSettings, session_factory):
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if getattr(app.state, "fts_runtime_active", False):
            raise RuntimeError("Network runtime already active")
        repository = OutboxRepository(session_factory, settings.lease_seconds)
        with lock_data_directory(settings.sqlite_path.parent):
            with ConsensusService(NodeConfig(settings.node_id, settings.sqlite_path),
                                  settings.private_key, settings.public_keys) as consensus:
                state = TransportState(settings.sqlite_path.parent / "transport.sqlite")
                auth = PeerAuth(settings, state)
                client = PeerClient(settings, auth)
                services = NetworkServices(settings, consensus, auth, state)
                workers = WorkerGroup(services, client, repository)
                app.state.fts_services = services
                app.state.fts_runtime_active = True
                try:
                    await workers.start()
                    logger.info("node_started nodeId=%s networkId=fts-v2", settings.node_id)
                    yield
                finally:
                    await workers.close()
                    await client.close()
                    state.close()
                    app.state.fts_runtime_active = False
    return lifespan
