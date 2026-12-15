# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The gate around every provider: ``decide()`` per recipient, before anything leaves.

Derived from the decide() chokepoint in the first outside provider extension, by
luke robinson (Apache-2.0), generalised so it names no provider.

Intents (ADR-276 rule 7): ``agents.send``, ``agents.reply``,
``workloads.offer.<tier>``. Resource: ``principal://@name:context``. The default
rules permit message traffic to a known peer, permit read and write offers, and
propose (hold for a person) any ``act`` offer. A site ``deny`` or ``propose``
outranks all three (deny > propose > permit).
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

SEND = "agents.send"
REPLY = "agents.reply"
OFFER = "workloads.offer"
TIER_FLOOR_ASK = "act"
ISSUER = "@authority:agents"
RULE_MESSAGES = "agents_peer_messages"
RULE_ACT = "agents_act_offer_asks"


def offer_intent(tier: str) -> str:
    return f"{OFFER}.{tier}"


@dataclass(frozen=True)
class Decision:
    permitted: bool
    decision: str  # permit | deny | propose_to_human | error
    reason: str = ""
    receipt: str = ""

    @property
    def held(self) -> bool:
        return self.decision == "propose_to_human"

    def to_dict(self) -> dict[str, Any]:
        return {
            "permitted": self.permitted,
            "decision": self.decision,
            "reason": self.reason,
            "receipt": self.receipt,
        }


#: ``decider(actor, intent, resource) -> Decision``. Never reachable from skill params.
Decider = Callable[[str, str, str], Decision]

_lock = threading.Lock()


def _ensure_rules(ctx: Any) -> None:
    from axiom.extensions.builtins.authz.rules import Rule
    from axiom.governance.intent import IntentPattern, register_intent
    from axiom.governance.resource import ResourcePattern

    for name in (SEND, REPLY, *(offer_intent(t) for t in ("read", "write", "act"))):
        register_intent(name)
    with _lock:
        have = {r.name for r in ctx.rule_engine.rules}
        res = ResourcePattern("principal://*")
        if f"{RULE_MESSAGES}:agents.*" not in have:
            for pat in ("agents.*", "workloads.*"):
                ctx.add_rule(
                    Rule(
                        name=f"{RULE_MESSAGES}:{pat}",
                        intent_pattern=IntentPattern(pat),
                        actor_pattern="*",
                        resource_pattern=res,
                        disposition="permit",
                        priority=-900,
                    )
                )
        if RULE_ACT not in have:
            ctx.add_rule(
                Rule(
                    name=RULE_ACT,
                    intent_pattern=IntentPattern(offer_intent("act")),
                    actor_pattern="*",
                    resource_pattern=res,
                    disposition="propose",
                )
            )


def axiom_decider(actor: str, intent: str, resource: str) -> Decision:
    """Axiom's ``decide()`` on the process-wide context. Any failure to decide is a refusal."""
    try:
        from axiom.extensions.builtins.authz.decide import decide
        from axiom.governance import ActionEnvelope
        from axiom.governance.capability import CapabilityToken
        from axiom.governance.classification import Classification
        from axiom.governance.intent import ActionIntent
        from axiom.governance.provenance import ProvenanceRef
        from axiom.governance.resource import ResourceRef
        from axiom.infra.authority import _principal_from_handle, default_tool_context

        dctx = default_tool_context()
        _ensure_rules(dctx)
        who = _principal_from_handle(actor)
        act, res, cls = ActionIntent(intent), ResourceRef.parse(resource), Classification.INTERNAL
        env = ActionEnvelope(
            actor=who,
            capability=CapabilityToken.for_call(
                issuer=_principal_from_handle(ISSUER),
                subject=who,
                intent=act,
                resource=res,
                classification=cls,
            ),
            classification=cls,
            context_fragment_id="extension://agents",
            provenance_parent=ProvenanceRef.synthetic(intent),
            federation_origin=None,
            intent=act,
            resource=res,
            deadline=None,
            dedup_key=f"agents-{uuid.uuid4().hex}",
            surface="agent_tool",
            strict=False,
        )
        verdict = decide(env, dctx)
    except Exception as exc:  # noqa: BLE001 - no verdict means nothing leaves
        return Decision(False, "error", f"decide() failed: {exc}")
    return Decision(
        verdict.is_permitted, verdict.decision.value, verdict.reason, verdict.receipt_fragment_id
    )
