# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The in-memory provider: the reference every other provider is measured against.

It speaks only the neutral vocabulary, over a hub object two nodes share. Written
first, so the seam and its conformance suite were shaped by the contract and not
by the first real provider. Selected by ``agents.a2a_provider = memory``.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import threading
from dataclasses import dataclass, field, replace

from .provider import AgentProvider, Capabilities, ProviderError
from .registry import register_provider
from .vocabulary import (
    DeliveryReceipt,
    Message,
    Outbound,
    Peer,
    Task,
    TaskState,
    Verification,
    WorkOffer,
)

_ids = itertools.count(1)


@dataclass
class MemoryNetwork:
    """The hub. Nodes on one network can address each other."""

    nodes: dict[str, MemoryProvider] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    tampered: set[str] = field(default_factory=set)

    def tamper(self, message_id: str) -> None:
        self.tampered.add(message_id)


_default = MemoryNetwork()


def default_network() -> MemoryNetwork:
    return _default


def _digest(m: Message) -> str:
    body = json.dumps(
        [m.id, m.sender, m.recipient, m.text, m.context_id, m.reply_to], ensure_ascii=False
    )
    return hashlib.sha256(body.encode()).hexdigest()


class MemoryProvider(AgentProvider):
    name = "memory"

    def __init__(
        self,
        principal: str = "@agent:local",
        network: MemoryNetwork | None = None,
        capabilities: Capabilities | None = None,
    ) -> None:
        self.principal = principal
        self.network = network if network is not None else _default
        self.capabilities = capabilities or Capabilities(
            key_custody="none",
            artifacts=True,
            input_required=True,
            task_offers=True,
            delivery_receipts=True,
            verification=True,
            signature_rule_2=False,
            hosted_mode=True,
        )
        self._inbox: list[Message] = []
        self._digests: dict[str, str] = {}
        self._tasks: dict[str, Task] = {}
        self._receipts: dict[str, list[DeliveryReceipt]] = {}
        with self.network.lock:
            self.network.nodes[principal] = self

    def whoami(self) -> str:
        return self.principal

    def peers(self) -> list[Peer]:
        return [Peer(p, True, "memory") for p in self.network.nodes if p != self.principal]

    def _target(self, to: str) -> MemoryProvider:
        node = self.network.nodes.get(to)
        if node is None:
            raise ProviderError(f"{to} is not reachable")
        return node

    def send(self, out: Outbound) -> str:
        node = self._target(out.to)
        mid = f"m-{next(_ids)}"
        msg = Message(
            id=mid,
            sender=self.principal,
            recipient=out.to,
            text=out.text,
            context_id=out.context_id,
            reply_to=out.reply_to,
            expects_answer=out.expects_answer,
            verified=None,
        )
        with self.network.lock:
            node._inbox.append(msg)
            node._digests[mid] = _digest(msg)
            self._receipts[mid] = [
                DeliveryReceipt(mid, "queued"),
                DeliveryReceipt(mid, "delivered"),
            ]
        return mid

    def offer(self, offer: WorkOffer) -> Task:
        if not self.capabilities.task_offers:
            return super().offer(offer)
        node = self._target(offer.to)
        tid = f"t-{next(_ids)}"
        task = Task(
            id=tid,
            state=TaskState.SUBMITTED,
            peer=offer.to,
            title=offer.title,
            tier=offer.tier,
            context_id=offer.context_id,
        )
        with self.network.lock:
            self._tasks[tid] = task
            node._tasks[tid] = replace(task, peer=self.principal)
        self.send(
            Outbound(
                to=offer.to,
                text=f"{offer.title}\n\n{offer.body}",
                expects_answer=True,
                context_id=offer.context_id,
            )
        )
        return task

    def set_task_state(self, task_id: str, state: TaskState) -> None:
        """The recipient side moves a task; the sender sees it on its next ``task`` call."""
        mine = self._tasks[task_id]
        self._tasks[task_id] = replace(mine, state=state)
        origin = self.network.nodes.get(mine.peer)
        if origin and task_id in origin._tasks:
            origin._tasks[task_id] = replace(origin._tasks[task_id], state=state)

    def inbox(self) -> list[Message]:
        with self.network.lock:
            return list(self._inbox)

    def consume(self, message_ids: list[str]) -> None:
        with self.network.lock:
            self._inbox = [m for m in self._inbox if m.id not in set(message_ids)]

    def task(self, task_id: str) -> Task:
        if not self.capabilities.task_offers:
            return super().task(task_id)
        if task_id not in self._tasks:
            raise ProviderError(f"no task {task_id}")
        return self._tasks[task_id]

    def tasks(self) -> list[Task]:
        return list(self._tasks.values())

    def receipts(self, message_id: str) -> list[DeliveryReceipt]:
        return list(self._receipts.get(message_id, []))

    def verify(self, message_id: str) -> Verification:
        msg = next((m for m in self._inbox if m.id == message_id), None)
        if msg is None:
            raise ProviderError(f"no message {message_id}")
        ok = message_id not in self.network.tampered and self._digests.get(message_id) == _digest(
            msg
        )
        return Verification(
            ok, signer=msg.sender, scheme="memory-digest", detail="" if ok else "digest mismatch"
        )


register_provider("memory", MemoryProvider)
