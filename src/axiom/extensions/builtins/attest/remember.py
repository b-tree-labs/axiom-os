# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Memory points at an entry when a person asks or an agent acts on it (ADR-292 D5, M1).

A person's "remember this" and an agent's act on an entry (it follows one up, closes an
obligation) write the same thing: a reference fragment through ``CompositionService``, holding
the pointer, the entry's labels and a one-line summary, never the entry's content
(:mod:`axiom.memory.references`). A chat turn that only mentions an entry writes nothing.
Recall is the existing reference recall: it re-reads the entry through the log's door with the
reader's rights at that moment, and an erased entry answers as its tombstone.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from axiom.memory import references as refs

log = logging.getLogger("axiom.attest.remember")

#: The assistant a person's "remember this" is made through.
ASSISTANT = "axi"
_factory: Callable[[], Any] | None = None


def set_composition(factory: Callable[[], Any] | None) -> None:
    """The node's memory write path; None restores the default (a test seam)."""
    global _factory
    _factory = factory


def composition() -> Any:
    if _factory is not None:
        return _factory()
    from axiom.extensions.builtins.memory.mcp_server import _build_default_composition

    return _build_default_composition()


def _handle(ctx: Any) -> str:
    return str(getattr(getattr(ctx, "principal", None), "handle", "") or "")


def remember(record: str, summary: str, *, ctx: Any, agents: set[str] | None = None) -> Any:
    """Write the reference fragment for ``record``; raises :class:`ReferenceRefused` when the
    writer may not read it, it is not a signed record, or the summary copies its content."""
    from . import doors

    who = _handle(ctx)
    return refs.write_reference(
        composition(), record=record, summary=summary, principal_id=who,
        agents=set(agents or {ASSISTANT}), caller=doors.caller_from_ctx(ctx),
    )  # fmt: skip


def acted_on(record: str, *, what: str, ctx: Any) -> Any | None:
    """An agent acted on ``record`` (``what`` is its one line): remember it as a person's ask is.
    Never raises: the act has happened, and a pointer that cannot be written is only logged."""
    try:
        return remember(record, what, ctx=ctx, agents={_handle(ctx) or ASSISTANT})
    except Exception as exc:  # noqa: BLE001
        log.info("no memory pointer for %s: %s", record, exc)
        return None


def on_chat_turn(text: str, *, ctx: Any) -> None:
    """A chat turn that mentions an entry. By decision M1 it writes nothing."""
    return None


__all__ = ["ASSISTANT", "acted_on", "composition", "on_chat_turn", "remember", "set_composition"]
