from dataclasses import replace
from types import MappingProxyType
from typing import Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from app.consensus.contracts import LEADER_ID, NETWORK_ID, NODE_IDS, PROTOCOL_VERSION, Certificate, ErrorCode, Proposal, Vote
from app.consensus.validation import parse_certificate, parse_vote, require
from app.core.block import Block
from app.core.canonical import to_canonical_json


class NodeSigner:
    def __init__(self, node_id: str, private_key: bytes | Ed25519PrivateKey,
                 trusted_keys: Mapping[str, bytes | Ed25519PublicKey]):
        require(node_id in NODE_IDS, ErrorCode.CONFIGURATION_ERROR, "Unknown local nodeId")
        require(set(trusted_keys) == set(NODE_IDS), ErrorCode.CONFIGURATION_ERROR,
                "Configure exactly the public keys of A, B and C")
        try:
            self._private_key = (Ed25519PrivateKey.from_private_bytes(private_key)
                                 if isinstance(private_key, bytes) else private_key)
            keys = {node: Ed25519PublicKey.from_public_bytes(key)
                    if isinstance(key, bytes) else key for node, key in trusted_keys.items()}
            require(isinstance(self._private_key, Ed25519PrivateKey)
                    and all(isinstance(key, Ed25519PublicKey) for key in keys.values()),
                    ErrorCode.CONFIGURATION_ERROR, "Expected Ed25519 keys")
            public_bytes = {node: key.public_bytes(Encoding.Raw, PublicFormat.Raw)
                            for node, key in keys.items()}
            require(len(set(public_bytes.values())) == 3, ErrorCode.CONFIGURATION_ERROR,
                    "Each node must have a distinct public key")
            require(self._private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
                    == public_bytes[node_id], ErrorCode.CONFIGURATION_ERROR,
                    "Local private key does not match the configured node identity")
        except (TypeError, ValueError) as error:
            from app.consensus.contracts import ConsensusError

            raise ConsensusError(ErrorCode.CONFIGURATION_ERROR, "Invalid Ed25519 key material") from error
        self.node_id = node_id
        self.keys = MappingProxyType(keys)
        self.public_hex = {node: key.hex() for node, key in public_bytes.items()}

    def sign(self, proposal_id: str, block: Block) -> Vote:
        vote = Vote(NETWORK_ID, PROTOCOL_VERSION, proposal_id, block.index,
                    block.hash, self.node_id, "APPROVE", "")
        signature = self._private_key.sign(to_canonical_json(vote.signing_payload()).encode("utf-8"))
        return replace(vote, signature=signature.hex())

    def verify(self, value: Vote | dict) -> Vote:
        vote = parse_vote(value)
        require(vote.node_id in self.keys, ErrorCode.UNKNOWN_NODE, "Unknown voting node")
        try:
            self.keys[vote.node_id].verify(bytes.fromhex(vote.signature),
                to_canonical_json(vote.signing_payload()).encode("utf-8"))
        except InvalidSignature as error:
            from app.consensus.contracts import ConsensusError

            raise ConsensusError(ErrorCode.INVALID_SIGNATURE, "Ed25519 vote verification failed") from error
        return vote

    def certificate(self, value: Certificate | dict, block: Block) -> Certificate:
        cert = parse_certificate(value)
        require((cert.height, cert.block_hash) == (block.index, block.hash),
                ErrorCode.INVALID_CERTIFICATE, "Certificate belongs to another block")
        voters: set[str] = set()
        for raw_vote in cert.votes:
            vote = self.verify(raw_vote)
            require((vote.proposal_id, vote.height, vote.block_hash)
                    == (cert.proposal_id, cert.height, cert.block_hash),
                    ErrorCode.INVALID_CERTIFICATE, "Vote belongs to another proposal")
            require(vote.node_id not in voters, ErrorCode.INVALID_CERTIFICATE, "Duplicate voting node")
            voters.add(vote.node_id)
        require(LEADER_ID in voters and len(voters) >= 2,
                ErrorCode.INVALID_CERTIFICATE, "Quorum requires A and a distinct follower")
        return cert

    def proposal(self, proposal: Proposal) -> None:
        vote = self.verify(proposal.leader_vote)
        require(vote.node_id == LEADER_ID, ErrorCode.NOT_LEADER,
                "Proposal needs a signed A vote")
        require((vote.proposal_id, vote.height, vote.block_hash)
                == (proposal.proposal_id, proposal.height, proposal.block.hash),
                ErrorCode.PROPOSAL_CONFLICT,
                "Leader vote does not authenticate this proposal")
