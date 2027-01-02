# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Two records: the admission receipt, and the chain of state receipts.

**The admission receipt** is a typed decision receipt in ADR-126's form:
``decision_type`` (``choice``), the ``options`` that existed, the one
``chosen``, the ``decider`` and its kind, the ``evidence`` as it stood, and an
``outcome`` that arrives later. A rule decides, so no confidence is stated.
The evidence is the three questions of ADR-297 D3, in order, each with its
answer. The repository has no shared Python type for ADR-126 (its one
implementation is a database row for incident cases), so this is the same
fields under the same names.

**A state receipt** is written for every state change of a workload and carries
the digest of the one before it (ADR-276 rule 5), so a workload's history is a
hash chain any holder can check with :func:`verify_chain`. ``signature`` is
empty in this slice: signing takes the node's key (ADR-276 rule 2) and comes
with the slice that sends receipts between nodes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any

from axiom.extensions.builtins.workloads.envelope import digest, thaw
from axiom.infra.identifiers import generate_id

ADMISSION_ID_PREFIX = "adm_"
#: What admission may choose. ``queue`` is an admission that waits for capacity.
OPTIONS: tuple[str, ...] = ("admit", "queue", "hold", "reject")
DECIDER = "@authority:workloads"
QUESTIONS: tuple[str, ...] = ("guard", "afford", "match")


def _frozen(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _frozen(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(v) for v in value)
    return value


@dataclass(frozen=True, eq=False)
class AdmissionReceipt:
    """The receiving node's decision on one offer (ADR-297 D3, ADR-126)."""

    id: str
    workload_id: str
    chosen: str
    evidence: tuple[Mapping[str, Any], ...]
    decided_at: datetime
    decision_type: str = "choice"
    options: tuple[str, ...] = OPTIONS
    decider: str = DECIDER
    decider_kind: str = "rule"
    outcome: str | None = None
    """Arrives later: how the admitted work ended. Never asserted at admission."""
    unmet: tuple[Mapping[str, Any], ...] = ()
    """Each reason the offer was refused or held, as ``{id, why, fix}`` (the chain envelope's shape)."""

    def __post_init__(self) -> None:
        if self.chosen not in self.options:
            raise ValueError(f"{self.chosen!r} is not one of {', '.join(self.options)}")
        object.__setattr__(self, "evidence", tuple(_frozen(e) for e in self.evidence))
        object.__setattr__(self, "unmet", tuple(_frozen(u) for u in self.unmet))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workload_id": self.workload_id,
            "decision_type": self.decision_type,
            "options": list(self.options),
            "chosen": self.chosen,
            "decider": self.decider,
            "decider_kind": self.decider_kind,
            "evidence": [thaw(e) for e in self.evidence],
            "decided_at": self.decided_at.isoformat(),
            "outcome": self.outcome,
            "unmet": [thaw(u) for u in self.unmet],
        }

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> AdmissionReceipt:
        return cls(
            id=doc["id"],
            workload_id=doc["workload_id"],
            chosen=doc["chosen"],
            evidence=tuple(doc.get("evidence") or ()),
            decided_at=datetime.fromisoformat(doc["decided_at"]),
            decision_type=doc.get("decision_type", "choice"),
            options=tuple(doc.get("options") or OPTIONS),
            decider=doc.get("decider", DECIDER),
            decider_kind=doc.get("decider_kind", "rule"),
            outcome=doc.get("outcome"),
            unmet=tuple(doc.get("unmet") or ()),
        )

    def __eq__(self, other: object) -> bool:
        return isinstance(other, AdmissionReceipt) and self.to_dict() == other.to_dict()

    def __hash__(self) -> int:
        return hash(self.id)


def new_admission_receipt(
    *,
    workload_id: str,
    chosen: str,
    evidence: Sequence[Mapping[str, Any]],
    decided_at: datetime,
    unmet: Sequence[Mapping[str, Any]] = (),
) -> AdmissionReceipt:
    return AdmissionReceipt(
        id=ADMISSION_ID_PREFIX + generate_id(),
        workload_id=workload_id,
        chosen=chosen,
        evidence=tuple(evidence),
        decided_at=decided_at,
        unmet=tuple(unmet),
    )


@dataclass(frozen=True, eq=False)
class StateReceipt:
    """One state change of one workload, linked to the change before it."""

    workload_id: str
    seq: int
    state: str
    reason: str
    at: datetime
    by: str
    """The node that wrote it."""
    previous: str
    """The digest of the receipt before this one; empty on the first."""
    detail: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    digest: str = ""
    signature: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "detail", _frozen(self.detail))

    def body(self) -> dict[str, Any]:
        """What the digest covers: everything except the digest and the signature."""
        return {
            "workload_id": self.workload_id,
            "seq": self.seq,
            "state": self.state,
            "reason": self.reason,
            "at": self.at.isoformat(),
            "by": self.by,
            "previous": self.previous,
            "detail": thaw(self.detail),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.body(), "digest": self.digest, "signature": self.signature}

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> StateReceipt:
        return cls(
            workload_id=doc["workload_id"],
            seq=int(doc["seq"]),
            state=doc["state"],
            reason=doc.get("reason", ""),
            at=datetime.fromisoformat(doc["at"]),
            by=doc.get("by", ""),
            previous=doc.get("previous", ""),
            detail=doc.get("detail") or {},
            digest=doc.get("digest", ""),
            signature=doc.get("signature", ""),
        )

    def __eq__(self, other: object) -> bool:
        return isinstance(other, StateReceipt) and self.to_dict() == other.to_dict()

    def __hash__(self) -> int:
        return hash((self.workload_id, self.seq, self.digest))


def next_receipt(
    previous: StateReceipt | None,
    *,
    workload_id: str,
    state: str,
    reason: str,
    at: datetime,
    by: str,
    detail: Mapping[str, Any] | None = None,
) -> StateReceipt:
    """The receipt that follows ``previous`` (or starts a chain), with its digest computed."""
    draft = StateReceipt(
        workload_id=workload_id,
        seq=0 if previous is None else previous.seq + 1,
        state=state,
        reason=reason,
        at=at,
        by=by,
        previous="" if previous is None else previous.digest,
        detail=detail or {},
    )
    return replace(draft, digest=digest(draft.body()))


def continues(previous: StateReceipt | None, receipt: StateReceipt) -> str:
    """Why ``receipt`` does not follow ``previous``, or "" when it does."""
    want_seq = 0 if previous is None else previous.seq + 1
    if receipt.seq != want_seq:
        return f"receipt {receipt.seq} does not follow receipt {want_seq - 1}"
    if receipt.previous != ("" if previous is None else previous.digest):
        return f"receipt {receipt.seq} does not carry the digest of the receipt before it"
    if previous is not None and receipt.workload_id != previous.workload_id:
        return f"receipt {receipt.seq} belongs to another workload"
    if receipt.digest != digest(receipt.body()):
        return f"receipt {receipt.seq} does not match its own digest"
    return ""


def verify_chain(receipts: Sequence[StateReceipt]) -> str:
    """Why a workload's history is not an unbroken chain, or "" when it is."""
    if not receipts:
        return "there are no receipts"
    previous: StateReceipt | None = None
    for receipt in receipts:
        why = continues(previous, receipt)
        if why:
            return why
        previous = receipt
    return ""


__all__ = [
    "ADMISSION_ID_PREFIX",
    "DECIDER",
    "OPTIONS",
    "QUESTIONS",
    "AdmissionReceipt",
    "StateReceipt",
    "continues",
    "new_admission_receipt",
    "next_receipt",
    "verify_chain",
]
