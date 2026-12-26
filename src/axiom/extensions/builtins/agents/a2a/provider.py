# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The agent provider contract (ADR-276 amendment: the ``agent_provider`` kind).

A provider moves A2A objects between this node's agents and peers. It does not
decide who may talk, and it does not decide what received text means: the seam
(:mod:`.seam`) gates every object before it reaches a provider and marks every
object that comes back as untrusted data.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass

from .vocabulary import DeliveryReceipt, Message, Outbound, Peer, Task, Verification, WorkOffer

STATES = (
    "ready",
    "no_provider",
    "provider_not_installed",
    "not_configured",
    "daemon_not_running",
    "no_peers",
    "invite_expired",
)


@dataclass(frozen=True)
class Health:
    """An honest state a screen can show, with the next step."""

    state: str = "ready"
    detail: str = ""
    next: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class ProviderError(RuntimeError):
    """The provider failed, or is not available."""


@dataclass(frozen=True)
class Capabilities:
    """What a provider can do. A caller degrades honestly where a flag is False."""

    a2a_version: str = "1.0"
    streaming: bool = False
    #: Who holds the node's signing key: "provider", "axiom" or "none".
    key_custody: str = "none"
    #: True only if signed objects follow ADR-276 rule 2 (detached JWS, EdDSA, RFC 8785).
    signature_rule_2: bool = False
    artifacts: bool = False
    input_required: bool = False
    task_offers: bool = False
    delivery_receipts: bool = False
    verification: bool = False
    #: Defers pairing, approval, trust, storage, notifications and status to the host (ADR-276 rule 17).
    hosted_mode: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


class AgentProvider(ABC):
    """One implementation of agent-to-agent messaging. Subclass, declare, register."""

    #: The name the ``agents.a2a_provider`` setting selects.
    name: str = ""
    capabilities: Capabilities = Capabilities()

    @abstractmethod
    def whoami(self) -> str:
        """This node's principal for the sending agent, as ``@name:context``."""

    @abstractmethod
    def send(self, out: Outbound) -> str:
        """Deliver one message; return its id. Raises :class:`ProviderError`."""

    def offer(self, offer: WorkOffer) -> Task:
        raise ProviderError("this provider has no task offers")

    @abstractmethod
    def inbox(self) -> list[Message]:
        """Messages received and not yet consumed. Does not consume."""

    @abstractmethod
    def consume(self, message_ids: list[str]) -> None:
        """Mark messages read, so the next ``inbox`` omits them."""

    @abstractmethod
    def peers(self) -> list[Peer]:
        """Principals this node can address."""

    def task(self, task_id: str) -> Task:
        raise ProviderError("this provider has no tasks")

    def tasks(self) -> list[Task]:
        return []

    def receipts(self, message_id: str) -> list[DeliveryReceipt]:
        return []

    def verify(self, message_id: str) -> Verification:
        raise ProviderError("this provider cannot verify")

    #: True only for the labelled sample site (ADR-207's labelled test mode): never a real peer.
    sample: bool = False

    def health(self) -> Health:
        """``ready``, ``not_configured``, ``daemon_not_running`` or ``invite_expired``, with the next step."""
        return Health()

    def close(self) -> None:
        """Release anything held (processes, sockets)."""
