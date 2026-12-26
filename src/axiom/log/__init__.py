# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The public calls an extension uses to write to logs and to emit platform events (ADR-292).

An extension reaches a log only through these calls and the log's doors, never through its
tables (PRD attestation 6g, rule 4):

    from axiom import log

    log.write("field_notes", "NOTE", {"title": "Pump checked", "fields": {"text": "ok"}},
              actor="@my-extension", actor_kind="machine")
    log.event("pump.checked", pump="p1", ok=True)

:func:`write` goes through the skill chokepoint (ADR-056) as the extension's own identity and
writes a plain entry in one step, signed for by the human accountable for that identity
(ADR-290 D8), with the ids of the operation running now. A signed log refuses it. :func:`event`
adds the extension's name, the operation's ids and the site to a structured platform event;
plain ``logging.getLogger`` keeps working beside it.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

__all__ = ["LogWriteRefused", "event", "write"]


class LogWriteRefused(RuntimeError):
    """The entry was not written; the message says why. Nothing was recorded."""


def write(
    log: str,
    type: str,  # noqa: A002 - the entry type, named as the declaration names it
    content: dict[str, Any],
    actor: str,
    actor_kind: str = "agent",
    *,
    site: str | None = None,
    meaning: str | None = None,
) -> dict[str, Any]:
    """Write one entry to the plain log ``log`` as ``actor`` and return the sealed record.

    ``content`` is ``{title?, body?, fields?}``. ``actor`` is the extension's or agent's own
    handle (``@name`` or ``@name:context``; a bare name is taken as ``@name``) and
    ``actor_kind`` is ``agent`` or ``machine``: a person writes as themselves, through their own
    session. The actor must hold a role the entry type lists at the site. Raises
    :class:`LogWriteRefused` when the entry is refused (a signed log, a missing role, a field a
    person must observe)."""
    from axiom.extensions.builtins.attest.skills import bind_default
    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.principal import PrincipalContext
    from axiom.infra.skill_dispatch import invoke_capability
    from axiom.infra.skills import SkillContext

    handle = actor if actor.startswith("@") else f"@{actor}"
    registry = bind_default()
    ctx = SkillContext(
        registry=registry,
        state_dir=get_user_state_dir(),
        logger=logging.getLogger("axiom.log.write"),
        principal=PrincipalContext(handle=handle, posture="attested", assured=True),
        actor=handle,
        surface="agent_tool",
    )
    params = {"logbook": log, "type": type, "content": content, "actor_kind": actor_kind,
              "site": site or _site() or None, "meaning": meaning, "source": "log.write"}  # fmt: skip
    result = invoke_capability(registry, "attest.write", params, ctx, surface="agent_tool")
    if not result.ok:
        raise LogWriteRefused("; ".join(result.errors or ["refused"]))
    return result.value["record"]


def _extension_of(module: str) -> str:
    """The extension a module belongs to: ``axiom.extensions.builtins.<name>...`` is ``<name>``,
    anything else its top-level package."""
    parts = module.split(".")
    if parts[:3] == ["axiom", "extensions", "builtins"] and len(parts) > 3:
        return parts[3]
    return parts[0]


def _site() -> str:
    """The site this node serves: the only one it is scoped to, else its home site, else none."""
    import os

    from axiom.infra.site_scope import deployment_sites

    served = deployment_sites()
    if served is not None and len(served) == 1:
        return next(iter(served))
    return (os.environ.get("AXIOM_SITE") or "").strip()


#: Keys the platform sets; a field of the same name would hide them.
_RESERVED = frozenset({"event", "extension", "site", "trace_id", "chain_id", "session_id"}) | frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__
) | {"message", "asctime"}


def event(name: str, /, **fields: Any) -> None:
    """Emit the structured platform event ``name`` with ``fields``.

    The record carries the calling extension's name, the ids of the operation running now (each
    only where it has one) and the site; the fields you pass ride beside them. A field named
    like one the platform sets (or one a log record owns, such as ``name``) is refused, not silently overwritten."""
    from axiom.infra import trace

    clash = sorted(_RESERVED & set(fields))
    if clash:
        raise ValueError(f"{clash} are set by the platform; name the field something else")
    module = sys._getframe(1).f_globals.get("__name__", "") or ""
    extension = _extension_of(module)
    extra: dict[str, Any] = {"event": name, "extension": extension, "site": _site(),
                             **trace.operation_ids(), **fields}  # fmt: skip
    logging.getLogger(f"axiom.event.{extension}").info(name, extra=extra)
