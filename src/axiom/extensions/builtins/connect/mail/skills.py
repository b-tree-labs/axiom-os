# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``mail.call`` — every mailbox operation, including a refusal, is one skill.

The dispatch is what puts the call on the HMAC-chained action audit
(``axiom.infra.audit_trail``). The record names the actor, account, scope,
operation, and item id. It does not name a body, a header, or a vault value.
"""

from __future__ import annotations

from typing import Any

from axiom.extensions.builtins.connect.mail.model import Grants
from axiom.extensions.builtins.connect.mail.service import MailService
from axiom.infra import audit_trail
from axiom.infra.skill_declarations import Precondition
from axiom.infra.skills import SkillContext, SkillRegistry, SkillResult, SkillSpec

_FORWARD = (
    "item_id", "since", "query", "page_token", "add", "remove",
    "folder", "hide_label", "subject", "body", "to", "headers", "thread_id",
)


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    operation = params.get("operation")
    actor = params.get("actor") or getattr(ctx, "actor", None)
    account = params.get("account")
    grants = params.get("grants") if isinstance(params.get("grants"), Grants) else Grants()
    connector = params.get("connector")
    if connector is None or not isinstance(account, str) or not isinstance(actor, str):
        result_errors = ("mail call requires an account, an actor, and a connector",)
        _note(actor if isinstance(actor, str) else "", account if isinstance(account, str) else "",
              "", operation if isinstance(operation, str) else "", None, "refused")
        return SkillResult(ok=False, errors=list(result_errors))
    service = MailService(grants=grants, connector=connector)
    forwarded = {key: params[key] for key in _FORWARD if key in params}
    result = service.call(operation if isinstance(operation, str) else None,
                          account=account, actor=actor, **forwarded)
    _note(actor, account, result.scope, result.operation, result.item_id, result.outcome)
    return SkillResult(ok=result.ok, errors=list(result.errors))


def _note(actor, account, scope, operation, item_id, outcome) -> None:
    audit_trail.note_access({
        "actor": actor,
        "account": account,
        "scope": scope,
        "operation": operation,
        "item_id": item_id,
        "outcome": outcome,
        "refused": outcome != "allowed",
    })


def bind(registry: SkillRegistry) -> None:
    if registry.has("mail.call"):
        return
    registry.register_skill(
        SkillSpec(
            name="mail.call",
            fn=run,
            description=(
                "One mailbox operation for an agent that holds the scope on "
                "that account. Scopes are read, label, move, draft, and send. "
                "Delete is not a scope."
            ),
            inputs={
                "operation": "list | search | get | label | mark_read | move | draft | send",
                "account": "account id",
                "actor": "agent principal the grant is checked against",
            },
            side_effects=True,
            idempotent=False,
            surfaces=("agent_tool", "mcp", "skill_md"),
            risk="reversible-write",
            requires=(
                Precondition(
                    id="mail-grant",
                    description="the actor holds this operation's scope on this account",
                    fix="grant that scope for this agent and account; the default is deny, and delete is not a scope",
                ),
            ),
        ),
        mutating=True,
    )
