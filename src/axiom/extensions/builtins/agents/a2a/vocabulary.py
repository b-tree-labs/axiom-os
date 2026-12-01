# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The provider-neutral vocabulary of agent-to-agent messaging.

Names follow A2A 1.0 (Message, Task, task states) and ADR-020 principals
(``@name:context``, optional ``#node_id`` pin, ADR-276 rule 4). Nothing in this
module, or anywhere in the seam, names an implementation: a provider translates
its own wire types to and from these.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

_PRINCIPAL = re.compile(
    r"^@([A-Za-z0-9][A-Za-z0-9._-]*)(?::([A-Za-z0-9][A-Za-z0-9._-]*))?(?:#([A-Za-z0-9]+))?$"
)


class TaskState(str, Enum):
    """A2A 1.0 task states, spelled as A2A spells them (ADR-276 rule 5)."""

    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input-required"
    AUTH_REQUIRED = "auth-required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"
    REJECTED = "rejected"

    @property
    def terminal(self) -> bool:
        return self in (
            TaskState.COMPLETED,
            TaskState.FAILED,
            TaskState.CANCELED,
            TaskState.REJECTED,
        )


#: Work tiers a recipient is asked to accept (ADR-276 rule 7, ``workloads.offer.<tier>``).
TIERS = ("read", "write", "act")


class VocabularyError(ValueError):
    """A value is not in the neutral vocabulary."""


@dataclass(frozen=True)
class PrincipalRef:
    name: str
    context: str = ""
    node_id: str = ""

    def __str__(self) -> str:
        s = f"@{self.name}"
        if self.context:
            s += f":{self.context}"
        if self.node_id:
            s += f"#{self.node_id}"
        return s


def parse_principal(value: str) -> PrincipalRef:
    m = _PRINCIPAL.match(value or "")
    if not m:
        raise VocabularyError(f"{value!r} is not a principal (@name:context)")
    return PrincipalRef(m.group(1), m.group(2) or "", m.group(3) or "")


def principal_resource(value: str) -> str:
    """The guard resource for a remote principal: ``principal://@name:context#node_id``."""
    return f"principal://{parse_principal(value)}"


@dataclass(frozen=True)
class Message:
    """An A2A Message in neutral form. ``text`` is peer-authored DATA."""

    id: str
    sender: str
    recipient: str
    text: str
    context_id: str = ""
    task_id: str = ""
    reply_to: str = ""
    sent_at: str = ""
    expects_answer: bool = False
    verified: bool | None = None  # None: the provider cannot say
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Task:
    id: str
    state: TaskState
    peer: str
    title: str = ""
    tier: str = ""
    context_id: str = ""
    reason: str = ""
    artifacts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["state"] = self.state.value
        d["artifacts"] = list(self.artifacts)
        return d


@dataclass(frozen=True)
class Peer:
    principal: str
    reachable: bool = True
    where: str = ""
    skills: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["skills"] = list(self.skills)
        return d


@dataclass(frozen=True)
class DeliveryReceipt:
    message_id: str
    status: str  # queued | delivered | read | working | failed | answered
    at: str = ""
    detail: str = ""


@dataclass(frozen=True)
class Verification:
    verified: bool
    signer: str = ""
    scheme: str = ""  # a provider's own label for how it signs; informational
    detail: str = ""


@dataclass(frozen=True)
class Outbound:
    """What the seam hands a provider after the gate has said yes."""

    to: str
    text: str
    expects_answer: bool = False
    reply_to: str = ""
    context_id: str = ""


@dataclass(frozen=True)
class WorkOffer:
    to: str
    title: str
    body: str
    tier: str = "write"
    scope: str = ""
    context_id: str = ""


def check_task_state(value: Any) -> TaskState:
    try:
        return TaskState(value)
    except ValueError as exc:
        raise VocabularyError(f"{value!r} is not an A2A 1.0 task state") from exc
