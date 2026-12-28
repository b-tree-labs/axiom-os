# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``attest.write``: software writes a plain entry as itself (ADR-292 D4, ADR-290 D8).

The public call is :func:`axiom.log.write`; this is its skill, so an agent over MCP and an
extension's code take one path, through the skill chokepoint. The acting identity is always the
context's principal, never a parameter: a caller cannot write as someone else by naming them.
The entry is signed for by the human the site holds accountable for that identity where one can
be traced, and by the identity itself where none can; the node seals it into the chain like any
entry. A signed log is refused: its entries need a person at the prompt (software never signs).
"""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillResult
from axiom.vega.identity.node_key import NodeKeyUnavailable

from .. import accountability, service
from ..roles import roles_for
from ..service import AttestRefused, Signatory
from ._common import fail, parse_fields, resolve_site

#: What may write here. A person writes as themselves, through their own session.
SOFTWARE_KINDS = ("agent", "machine")


def write(params: dict[str, Any], ctx: Any = None) -> SkillResult:
    if ctx is None or getattr(ctx, "principal", None) is None:
        return fail("software writes as its own identity; no identity is bound, nothing was written")
    kind = str(params.get("actor_kind") or "agent")
    if kind not in SOFTWARE_KINDS:
        return fail(
            f"actor_kind is one of {list(SOFTWARE_KINDS)}: a person writes as themselves "
            f"({kind!r} given); nothing was written"
        )
    site, err = resolve_site(params)
    if err:
        return fail(err)
    for key in ("logbook", "type"):
        if not params.get(key):
            return fail(f"{key} is required")
    from .. import registry
    from ..logbooks import LogbookError

    try:
        book = registry.get(str(params["logbook"]))
    except LogbookError as exc:
        return fail(str(exc))
    if book.signed:
        return fail(
            f"{book.id} is a signed log: its entries are signed by a person at the prompt, "
            "which software cannot do; propose one with attest.propose. Nothing was written"
        )
    actor = ctx.principal.handle
    content_in = params.get("content")
    try:
        if isinstance(content_in, dict):
            content = {"title": str(content_in.get("title") or ""),
                       "fields": dict(content_in.get("fields") or {})}  # fmt: skip
            if content_in.get("body"):
                content["body"] = content_in["body"]
        else:
            content = {"title": str(params.get("title") or ""),
                       "fields": parse_fields(params.get("fields"))}  # fmt: skip
            if params.get("body"):
                content["body"] = params["body"]
        who = Signatory(
            principal=ctx.principal.__class__(handle=actor, posture="attested", assured=True),
            roles=roles_for(actor, site, state_dir=ctx.state_dir),
            display=actor,
        )
        signed_for = accountability.resolve(actor, kind)
        record = service.record_entry(
            site_id=site, logbook=book.id, entry_type=params["type"], content=content, by=who,
            meaning=params.get("meaning") or None, occurred_at=params.get("occurred_at") or None,
            origin=kind, source=str(params.get("source") or "software"), signed_for=signed_for,
        )  # fmt: skip
    except (AttestRefused, ValueError) as exc:
        return fail(str(exc))
    except NodeKeyUnavailable as exc:
        return fail(f"the node key is not available: {exc}; nothing was written")
    return SkillResult(
        ok=True,
        value={"record": record},
        actions_taken=[f"wrote entry #{record['seq']} to {record['logbook']} as {actor}"],
    )
