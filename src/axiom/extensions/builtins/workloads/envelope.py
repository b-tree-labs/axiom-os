# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The offer envelope: a ``WorkOffer`` and what travels beside it (ADR-297 D2).

The a2a vocabulary's ``WorkOffer`` carries the addressee, a title, a body, the
tier, a scope and a context. ADR-276 rule 5 gives a workload more: a kind,
inputs, a deadline, a priority, an idempotency key, an origin and an owner; and
ADR-297 D4 gives it needs. ``WorkOffer`` is not changed here (that takes an
amendment to ADR-276). One frozen envelope carries the offer and the rest.

On the wire the envelope is a typed, versioned JSON document. It rides the
offer's ``body`` (:func:`offer_to_body`), so any provider that can carry an
offer, or a message that expects an answer, can carry it. This module turns the
envelope into that document and back; sending it between nodes is a later slice.

The same document, canonically encoded, is the body ADR-276 rule 5 compares
when an offer is delivered twice.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime
from types import MappingProxyType
from typing import Any

from axiom.extensions.builtins.agents.a2a.vocabulary import (
    PrincipalRef,
    VocabularyError,
    WorkOffer,
    parse_principal,
)
from axiom.extensions.builtins.workloads.fit import (
    Egress,
    ExecutionTarget,
    Isolation,
    Needs,
    Placement,
    Reach,
    Resources,
)
from axiom.governance.classification import Classification
from axiom.infra.chain_ledger import PRIORITIES

ENVELOPE_TYPE = "axiom.workloads.offer"
ENVELOPE_VERSION = 1

#: Hosted work runs at the chain ledger's ``background`` priority unless the offer says otherwise (D6).
DEFAULT_PRIORITY = "background"


class EnvelopeError(ValueError):
    """An envelope that is malformed, or text that is not an envelope of a known version."""


def priority_rank(priority: str) -> int:
    """A priority as a number, larger first to run. ``background`` is 0, as a workload's default is."""
    return len(PRIORITIES) - 1 - PRIORITIES.index(priority)


def thaw(value: Any) -> Any:
    """A frozen mapping or tuple as plain ``dict`` and ``list``, for JSON and for schema checks."""
    if isinstance(value, Mapping):
        return {str(k): thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(v) for v in value]
    return value


def freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in value)
    return value


def _empty() -> Mapping[str, Any]:
    return MappingProxyType({})


@dataclass(frozen=True, eq=False)
class OfferEnvelope:
    """One offer, as every source makes it."""

    offer: WorkOffer
    kind: str
    owner: PrincipalRef
    """The person accountable for the work."""
    origin: str
    """The node the offer came from."""
    idempotency_key: str
    needs: Needs
    offered_by: str = ""
    """The principal that makes the offer, and the actor GUARD decides on. The owner, when empty."""
    offerer: str = ""
    """Whose share of a pool this counts against, and whose fallback applies: a repository
    as owner/name for a forge job, otherwise the origin node."""
    pool: str = ""
    inputs: Mapping[str, Any] = field(default_factory=_empty)
    deadline: datetime | None = None
    priority: str = DEFAULT_PRIORITY
    """One of the chain ledger's priority classes."""
    parent: str | None = None
    """The workload this one was split from."""

    def __post_init__(self) -> None:
        if not isinstance(self.offer, WorkOffer):
            raise EnvelopeError("an envelope carries a WorkOffer")
        if not self.kind:
            raise EnvelopeError("an offer names its kind")
        if not isinstance(self.owner, PrincipalRef):
            raise EnvelopeError("an offer's owner is a principal")
        if not self.origin:
            raise EnvelopeError("an offer names the node it came from")
        if not self.idempotency_key:
            raise EnvelopeError("an offer carries an idempotency key; (origin, key) identifies it")
        if not isinstance(self.needs, Needs):
            raise EnvelopeError("an offer states its needs")
        if self.priority not in PRIORITIES:
            raise EnvelopeError(
                f"{self.priority!r} is not a priority; the priorities are {', '.join(PRIORITIES)}"
            )
        if self.deadline is not None and self.deadline.tzinfo is None:
            raise EnvelopeError("a deadline is a time with a zone")
        offered_by = self.offered_by or str(self.owner)
        try:
            parse_principal(offered_by)
        except VocabularyError as exc:
            raise EnvelopeError(f"an offer is made by a principal: {exc}") from exc
        object.__setattr__(self, "offered_by", offered_by)
        object.__setattr__(self, "offerer", self.offerer or self.origin)
        object.__setattr__(self, "inputs", freeze(self.inputs))

    def __eq__(self, other: object) -> bool:
        return isinstance(other, OfferEnvelope) and envelope_to_document(self) == envelope_to_document(other)

    def __hash__(self) -> int:
        return hash(body_digest(self))


# ---- documents ---------------------------------------------------------------


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _moment(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def resources_to_document(r: Resources) -> dict[str, Any]:
    return {f.name: getattr(r, f.name) for f in fields(Resources)}


def resources_from_document(doc: Mapping[str, Any]) -> Resources:
    return Resources(**{f.name: doc.get(f.name, 0) for f in fields(Resources)})


def _egress(entries: Any) -> tuple[Egress, ...]:
    return tuple(Egress(address=e["address"], purpose=e["purpose"]) for e in entries or ())


def needs_to_document(n: Needs) -> dict[str, Any]:
    return {
        "kind": n.kind,
        "classification": n.classification.value,
        "reach": n.reach.value,
        "resources": resources_to_document(n.resources),
        "isolation": n.isolation.value,
        "controlled_code": bool(n.controlled_code),
        "egress": [{"address": e.address, "purpose": e.purpose} for e in n.egress],
        "data_readable": list(n.data_readable),
    }


def needs_from_document(doc: Mapping[str, Any]) -> Needs:
    return Needs(
        kind=doc["kind"],
        classification=Classification(doc["classification"]),
        reach=Reach(doc["reach"]),
        resources=resources_from_document(doc.get("resources") or {}),
        isolation=Isolation(doc["isolation"]),
        controlled_code=bool(doc.get("controlled_code", False)),
        egress=_egress(doc.get("egress")),
        data_readable=tuple(doc.get("data_readable") or ()),
    )


def target_to_document(t: ExecutionTarget) -> dict[str, Any]:
    return {
        "id": t.id,
        "placement": t.placement.value,
        "kinds": list(t.kinds),
        "classification": t.classification.value,
        "reach": t.reach.value,
        "resources": resources_to_document(t.resources),
        "cap": resources_to_document(t.cap),
        "isolation": [i.value for i in t.isolation],
        "requires_controlled_execution": bool(t.requires_controlled_execution),
        "egress": [{"address": e.address, "purpose": e.purpose} for e in t.egress],
        "data_readable": list(t.data_readable),
        "pool": t.pool,
        "reach_state": t.reach_state,
        "windows": list(t.windows),
        "queue": t.queue,
        "allocation": t.allocation,
        "authorized_persons_ref": t.authorized_persons_ref,
    }


def target_from_document(doc: Mapping[str, Any]) -> ExecutionTarget:
    return ExecutionTarget(
        id=doc["id"],
        placement=Placement(doc["placement"]),
        kinds=tuple(doc.get("kinds") or ()),
        classification=Classification(doc["classification"]),
        reach=Reach(doc["reach"]),
        resources=resources_from_document(doc.get("resources") or {}),
        cap=resources_from_document(doc.get("cap") or {}),
        isolation=tuple(Isolation(i) for i in doc.get("isolation") or ()),
        requires_controlled_execution=bool(doc.get("requires_controlled_execution", False)),
        egress=_egress(doc.get("egress")),
        data_readable=tuple(doc.get("data_readable") or ()),
        pool=doc.get("pool") or "",
        reach_state=doc.get("reach_state") or "verified",
        windows=tuple(doc.get("windows") or ()),
        queue=doc.get("queue") or "",
        allocation=doc.get("allocation") or "",
        authorized_persons_ref=doc.get("authorized_persons_ref") or "",
    )


def offer_to_document(offer: WorkOffer) -> dict[str, Any]:
    return {f.name: getattr(offer, f.name) for f in fields(WorkOffer)}


def offer_from_document(doc: Mapping[str, Any]) -> WorkOffer:
    return WorkOffer(**{f.name: doc[f.name] for f in fields(WorkOffer) if f.name in doc})


def envelope_to_document(env: OfferEnvelope) -> dict[str, Any]:
    """The envelope as a typed, versioned document: what rides the offer's body."""
    return {
        "type": ENVELOPE_TYPE,
        "version": ENVELOPE_VERSION,
        "offer": offer_to_document(env.offer),
        "kind": env.kind,
        "owner": str(env.owner),
        "origin": env.origin,
        "idempotency_key": env.idempotency_key,
        "needs": needs_to_document(env.needs),
        "offered_by": env.offered_by,
        "offerer": env.offerer,
        "pool": env.pool,
        "inputs": thaw(env.inputs),
        "deadline": _iso(env.deadline),
        "priority": env.priority,
        "parent": env.parent,
    }


def envelope_from_document(doc: Any) -> OfferEnvelope:
    if not isinstance(doc, Mapping) or doc.get("type") != ENVELOPE_TYPE:
        raise EnvelopeError(f"not an offer envelope: its type is not {ENVELOPE_TYPE}")
    if doc.get("version") != ENVELOPE_VERSION:
        raise EnvelopeError(
            f"offer envelope version {doc.get('version')!r} is not understood here; "
            f"this node reads version {ENVELOPE_VERSION}"
        )
    try:
        return OfferEnvelope(
            offer=offer_from_document(doc["offer"]),
            kind=doc["kind"],
            owner=parse_principal(doc["owner"]),
            origin=doc["origin"],
            idempotency_key=doc["idempotency_key"],
            needs=needs_from_document(doc["needs"]),
            offered_by=doc.get("offered_by") or "",
            offerer=doc.get("offerer") or "",
            pool=doc.get("pool") or "",
            inputs=doc.get("inputs") or {},
            deadline=_moment(doc.get("deadline")),
            priority=doc.get("priority") or DEFAULT_PRIORITY,
            parent=doc.get("parent"),
        )
    except EnvelopeError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise EnvelopeError(f"the offer envelope is malformed: {exc}") from exc


def canonical(document: Any) -> bytes:
    """Canonical bytes of a JSON document: sorted keys, no whitespace."""
    return json.dumps(
        thaw(document), sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
    ).encode("utf-8")


def digest(document: Any) -> str:
    return hashlib.sha256(canonical(document)).hexdigest()


def canonical_body(env: OfferEnvelope) -> bytes:
    """The body ADR-276 rule 5 compares when ``(origin, idempotency_key)`` repeats."""
    return canonical(envelope_to_document(env))


def body_digest(env: OfferEnvelope) -> str:
    return hashlib.sha256(canonical_body(env)).hexdigest()


def offer_to_body(env: OfferEnvelope) -> str:
    """The text to put in ``WorkOffer.body`` when the offer goes through a provider."""
    return canonical_body(env).decode("utf-8")


def offer_from_text(text: str) -> OfferEnvelope:
    """Read an envelope out of an offer's body, or out of a message that carries one.

    A provider with no task objects delivers an offer as its title, a blank
    line and its body, so the document is looked for after the first blank line
    as well. Anything else is refused: peer text is data, and text that is not
    an envelope is never taken for work.
    """
    candidates = [text or ""]
    if "\n\n" in (text or ""):
        candidates.append(text.split("\n\n", 1)[1])
    last: Exception | None = None
    for candidate in candidates:
        try:
            return envelope_from_document(json.loads(candidate))
        except (ValueError, EnvelopeError) as exc:
            last = exc
    raise EnvelopeError(f"the text carries no offer envelope: {last}")


__all__ = [
    "DEFAULT_PRIORITY",
    "ENVELOPE_TYPE",
    "ENVELOPE_VERSION",
    "EnvelopeError",
    "OfferEnvelope",
    "body_digest",
    "canonical",
    "canonical_body",
    "digest",
    "envelope_from_document",
    "envelope_to_document",
    "freeze",
    "needs_from_document",
    "needs_to_document",
    "offer_from_document",
    "offer_from_text",
    "offer_to_body",
    "offer_to_document",
    "priority_rank",
    "resources_from_document",
    "resources_to_document",
    "target_from_document",
    "target_to_document",
    "thaw",
]
