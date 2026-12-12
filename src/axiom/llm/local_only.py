# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Whether local-only mode is in force for the call being made (ADR-293). Local-only means every call.

Three declarations, any one of which is enough:

- the workspace: setting ``routing.local_only`` (project scope wins); an unreadable store reads as
  declared, so damage never loosens the posture;
- the process: ``--local-only`` at start, or ``/local-only on`` in a terminal chat, which is one
  person's process;
- the turn: a serving surface runs a local-only conversation's turn inside ``scoped(True)``.

The gateway reads ``effective_tier`` at every entry point, so a call that asked for no tier (an
extraction, a summary, a title) routes local too. It only ever tightens a tier. It also applies the
provenance rules of ADR-304 (``axiom.llm.provenance``): a declared enclave node, a labelled source in the
call's turn, or a tainted session.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar

CONTROLLED = "export_controlled"

_process = False
_turn: ContextVar[bool] = ContextVar("axiom_local_only_turn", default=False)


def workspace_declared() -> bool:
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        return bool(SettingsStore().get("routing.local_only", False))
    except Exception:  # noqa: BLE001 - a store that cannot be read is the restrictive reading
        return True


def declare_process() -> None:
    global _process
    _process = True


def clear_process() -> None:
    global _process
    _process = False


def process_declared() -> bool:
    return _process


@contextlib.contextmanager
def scoped(on: bool) -> Iterator[None]:
    """Run a block (one turn) local-only when ``on``; a no-op otherwise."""
    token = _turn.set(_turn.get() or on)
    try:
        yield
    finally:
        _turn.reset(token)


def active() -> bool:
    return _turn.get() or _process or workspace_declared()


def effective_tier(routing_tier: str, *, record: bool = True) -> str:
    """The tier a call is routed at: controlled whenever local-only is in force, else as asked.

    Then provenance (ADR-304): a declared enclave node, an export-control-labelled source in the call's
    turn, or a tainted session routes it controlled too. ``record`` writes the decision's evidence to the
    signed audit log; a prediction (``preview_provider``) passes False.
    """
    if routing_tier == CONTROLLED:
        return CONTROLLED
    if active():
        return CONTROLLED
    from axiom.llm import provenance

    decision = provenance.decide(routing_tier)
    if record:
        provenance.record(decision, routing_tier)
    return decision.tier
