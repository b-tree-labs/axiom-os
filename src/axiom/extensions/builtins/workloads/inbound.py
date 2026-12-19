# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""An offer received from a peer node, decided here (ADR-276 rule 7, ADR-297 D2 and D3).

A received object passes, in order: its signature; the peer's state (WARDEN:
only a ``federated`` peer's offers are heard at all); then admission's three
questions. The agent seam has already refused an unverified message and asked
GUARD about the sender before a message reaches this module; this module asks
the peer's state, reads the envelope out of the message, checks that the sender
is the party the envelope says is offering, and admits.

Peer text is data. A message that carries no envelope is not work, whatever
its words say.

The result goes back as a document in the shape of a signed object
(``signature`` with ``alg``, ``kid`` and ``value``). The value is empty in this
slice: signing takes the node's key (ADR-276 rule 2) and arrives with the slice
that carries offers between real nodes. What the document does carry is the
workload's receipt chain, which the asker can check link by link.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from axiom.extensions.builtins.agents.a2a.gate import Decider
from axiom.extensions.builtins.agents.a2a.vocabulary import VocabularyError, parse_principal
from axiom.extensions.builtins.workloads.admission import AdmissionResult
from axiom.extensions.builtins.workloads.afford import AffordFn
from axiom.extensions.builtins.workloads.envelope import EnvelopeError, digest, offer_from_text, thaw
from axiom.extensions.builtins.workloads.fallback import FallbackPlan
from axiom.extensions.builtins.workloads.fit import Refusal
from axiom.extensions.builtins.workloads.receipts import StateReceipt, verify_chain
from axiom.extensions.builtins.workloads.store import WorkloadEntry

RESULT_TYPE = "axiom.workloads.result"
RESULT_VERSION = 1
#: The one peer state whose offers are heard (ADR-276 rule 7).
FEDERATED = "federated"
SIGNATURE_ALG = "EdDSA"

#: ``peer_state(node_id) -> state``: WARDEN's answer for a peer node.
PeerState = Callable[[str], str]


@dataclass(frozen=True)
class Heard:
    """What became of one received message."""

    message_id: str
    sender: str
    heard: list[str] = field(default_factory=list)
    """The checks it reached, in order: signature, peer_state, guard, afford, match."""
    result: AdmissionResult | None = None
    unmet: list[dict[str, str]] = field(default_factory=list)
    """Why it was not heard as an offer, when ``result`` is ``None``."""


def receive_offer(
    message: Mapping[str, Any],
    *,
    host: Any,
    peer_state: PeerState,
    guard: Decider,
    afford: AffordFn,
    now: datetime,
    fallbacks: Sequence[FallbackPlan] = (),
) -> Heard:
    """Decide one message the agent seam let through. ``host`` is the receiving node's ``Host``."""
    message_id = str(message.get("id") or "")
    sender = str(message.get("sender") or "")
    heard: list[str] = []

    def refuse(code: str, why: str, fix: str) -> Heard:
        return Heard(message_id, sender, heard, None, [Refusal(code, why, fix).to_unmet()])

    heard.append("signature")
    if message.get("verified") is False:
        return refuse(
            "signature_not_verified",
            f"the message from {sender} did not verify against the peer's pinned key",
            "the peer sends it again, signed by the key this node has pinned for it",
        )
    try:
        who = parse_principal(sender)
    except VocabularyError as exc:
        return refuse("bad_sender", str(exc), "the peer addresses itself as @name:context#node_id")

    heard.append("peer_state")
    node_id = who.node_id or who.context
    state = peer_state(node_id)
    if state != FEDERATED:
        return refuse(
            "peer_not_federated",
            f"the peer node {node_id} is {state or 'not known'} here, and only a federated "
            "peer's offers are heard",
            "federate with the peer first; an offer from it is then decided like any other",
        )
    try:
        envelope = offer_from_text(str(message.get("text") or ""))
    except EnvelopeError as exc:
        return refuse(
            "not_an_offer",
            f"the message carries no offer envelope ({exc}); peer text is data and is never taken for work",
            "offer the work as a declared kind, with its envelope in the offer's body",
        )
    try:
        offered_by = parse_principal(envelope.offered_by)
    except VocabularyError:
        offered_by = None
    if offered_by != who or envelope.origin != node_id:
        return refuse(
            "sender_is_not_the_offerer",
            f"the message is from {sender} and its envelope says {envelope.offered_by} at "
            f"{envelope.origin} is offering; a peer offers only in its own name",
            "the offering agent sends its own offer from its own node",
        )
    result = host.offer(envelope, guard=guard, afford=afford, now=now, fallbacks=fallbacks)
    heard.extend(e["question"] for e in result.receipt.evidence if e["answer"] != "not asked")
    return Heard(message_id, sender, heard, result, [])


def _covered(workload: Mapping[str, Any], receipts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {"type": RESULT_TYPE, "version": RESULT_VERSION, "workload": workload, "receipts": list(receipts)}


def result_document(entry: WorkloadEntry, receipts: Sequence[StateReceipt], *, node: str) -> dict[str, Any]:
    """A workload's state, outputs and receipt chain, as the receiving node returns them."""
    w = entry.workload
    workload = {
        "id": w.id,
        "kind": w.kind,
        "origin": w.origin,
        "idempotency_key": w.idempotency_key,
        "state": w.state.value,
        "reason": w.reason,
        "run_id": w.run_id,
        "outputs": thaw(w.outputs),
    }
    chain = [r.to_dict() for r in receipts]
    return {
        **_covered(workload, chain),
        "signature": {"alg": SIGNATURE_ALG, "kid": node, "value": ""},
    }


def verify_result_document(doc: Mapping[str, Any]) -> str:
    """Why a returned result cannot be relied on, or "" when its history holds together.

    Checks the receipt chain, that the chain ends in the state the document
    claims, and that completed outputs are the ones the completing receipt
    recorded. It does not check ``signature``: nothing signs yet.
    """
    if doc.get("type") != RESULT_TYPE or doc.get("version") != RESULT_VERSION:
        return "not a workload result of a version this node reads"
    workload = doc.get("workload") or {}
    try:
        chain = [StateReceipt.from_dict(r) for r in doc.get("receipts") or ()]
    except (KeyError, TypeError, ValueError) as exc:
        return f"a receipt is malformed: {exc}"
    broken = verify_chain(chain)
    if broken:
        return broken
    last = chain[-1]
    if last.workload_id != workload.get("id") or last.state != workload.get("state"):
        return "the receipts do not end in the state the result claims"
    if last.state == "completed" and last.detail.get("outputs_digest") != digest(workload.get("outputs") or {}):
        return "the outputs are not the ones the completing receipt recorded"
    return ""


__all__ = [
    "FEDERATED",
    "RESULT_TYPE",
    "RESULT_VERSION",
    "Heard",
    "PeerState",
    "receive_offer",
    "result_document",
    "verify_result_document",
]
