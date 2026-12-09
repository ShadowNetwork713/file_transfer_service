import asyncio
import logging

from starlette.concurrency import run_in_threadpool

from app.consensus.contracts import CommittedBlock, ConsensusError, RegistrationResult, VoteStatus
from app.core.record import Record
from app.network.peer_client import PeerClient
from app.network.peer_protocol import PeerError
from app.network.routes import NetworkServices

logger = logging.getLogger(__name__)
CONFLICTS = {"GENESIS_MISMATCH", "BLOCK_CONFLICT", "PROPOSAL_CONFLICT", "NETWORK_MISMATCH", "CHAIN_INVALID"}


class Coordinator:
    def __init__(self, services: NetworkServices, client: PeerClient):
        self.services = services
        self.client = client
        self._operation_lock = services.operation_lock

    def _conflict(self, error) -> None:
        if (isinstance(error, ConsensusError)
                and error.code != "CHAIN_INVALID" and not error.verified_conflict):
            return
        if error.code in CONFLICTS:
            self.services.state.stop(str(error.code))
            logger.error("network_halted nodeId=%s code=%s", self.services.settings.node_id, error.code)

    async def deliver(self, record: Record) -> RegistrationResult:
        self.services.state.ensure_running()
        if self.services.settings.node_id == "A":
            return await self.services.mutate(self.services.consensus.submit_record, record)
        return await self.client.submit_record(record)

    async def synchronize_peer(self, node: str) -> int:
        async with self._operation_lock:
            self.services.state.ensure_running()
            try:
                local = await run_in_threadpool(self.services.consensus.get_status)
                remote = await self.client.status(node)
                if not local.chain_valid or not remote.chain_valid:
                    raise PeerError("CHAIN_INVALID", "Cannot synchronize an invalid chain")
                if local.genesis_hash != remote.genesis_hash:
                    raise PeerError("GENESIS_MISMATCH", "Peer genesis differs from local genesis")
                common_height = min(local.height, remote.height)
                local_common = await run_in_threadpool(self.services.consensus.get_committed_block, common_height)
                remote_common = await self.client.block(node, common_height)
                remote_common = await run_in_threadpool(self.services.consensus.verify_committed_block,
                    remote_common.block, remote_common.certificate)
                if (local_common.block.to_dict() != remote_common.block.to_dict()
                        or (common_height > 0 and local_common.certificate.proposal_id
                            != remote_common.certificate.proposal_id)):
                    raise PeerError("BLOCK_CONFLICT", "Certified committed prefixes differ")
                if remote.height == common_height and remote.tip_hash != remote_common.block.hash:
                    raise PeerError("PEER_BAD_RESPONSE", "Peer status does not match its committed block", 502)
                count = 0
                for height in range(local.height + 1, remote.height + 1):
                    self.services.state.ensure_running()
                    block = await self.client.block(node, height)
                    if height == remote.height and block.block.hash != remote.tip_hash:
                        raise PeerError("PEER_BAD_RESPONSE", "Peer status does not match its committed tip", 502)
                    self.services.state.ensure_running()
                    await run_in_threadpool(self.services.consensus.accept_commit, block.block, block.certificate)
                    count += 1
                    logger.info("sync_block nodeId=%s peer=%s height=%s blockHash=%s",
                                local.node_id, node, height, block.block.hash)
                return count
            except (PeerError, ConsensusError) as error:
                self._conflict(error)
                raise

    async def synchronize(self) -> None:
        for node in self.services.settings.peers:
            if node == self.services.settings.node_id:
                continue
            try:
                await self.synchronize_peer(node)
            except (PeerError, ConsensusError) as error:
                logger.warning("sync_error nodeId=%s peer=%s code=%s", self.services.settings.node_id, node, error.code)
                if self.services.state.halted:
                    break

    async def propose_once(self) -> CommittedBlock | None:
        if self.services.settings.node_id != "A":
            return None
        async with self._operation_lock:
            self.services.state.ensure_running()
            try:
                proposal = await run_in_threadpool(self.services.consensus.propose_pending)
                if proposal is None:
                    return None
                self.services.state.ensure_running()
                result = await run_in_threadpool(self.services.consensus.accept_vote, proposal.leader_vote)
            except ConsensusError as error:
                self._conflict(error)
                raise
            if result.status != VoteStatus.COMMITTED:
                async def obtain(node):
                    try:
                        return await self.client.propose(node, proposal)
                    except PeerError as error:
                        logger.warning("proposal_delivery peer=%s proposalId=%s code=%s", node, proposal.proposal_id, error.code)
                        return error

                responses = await asyncio.gather(obtain("B"), obtain("C"))
                for response in responses:
                    if isinstance(response, PeerError) and response.code in (
                            "NETWORK_MISMATCH", "GENESIS_MISMATCH", "CHAIN_INVALID"):
                        self._conflict(response)
                        raise response
                for vote in responses:
                    if isinstance(vote, PeerError):
                        continue
                    self.services.state.ensure_running()
                    if vote is not None:
                        try:
                            result = await run_in_threadpool(self.services.consensus.accept_vote, vote)
                        except ConsensusError as error:
                            self._conflict(error)
                            if self.services.state.halted:
                                raise

                            logger.warning("vote_rejected peer=%s proposalId=%s code=%s",
                                           vote.node_id, proposal.proposal_id, error.code)
            if result.status == VoteStatus.COMMITTED:
                self.services.state.ensure_running()
                logger.info("commit nodeId=A proposalId=%s blockHash=%s height=%s",
                            proposal.proposal_id, proposal.block.hash, proposal.height)

                async def broadcast(node):
                    try:
                        await self.client.commit(node, result.committed)
                    except PeerError as error:
                        logger.warning("commit_notification peer=%s height=%s code=%s", node, proposal.height, error.code)

                await asyncio.gather(broadcast("B"), broadcast("C"))
                return result.committed
            return None
