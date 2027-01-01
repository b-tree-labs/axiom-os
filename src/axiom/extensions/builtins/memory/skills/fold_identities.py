# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``memory.fold_identities``: fold other spellings of the owner's name into it.

Runs daily on its own (the extension's schedule). With no arguments it reads the
install's own ledger, which is personal, and folds what
:mod:`axiom.memory.identity_fold` says is safe to fold without asking. A spelling it
will not fold by rule is reported in ``needs_decision``; ``only`` merges named
spellings once a person has decided, and ``undo`` reverses a run.

The owner is the pinned ``memory.default_principal``, else the node identity's
owner. With neither, there is nobody to fold into, and the run says so and changes
nothing.
"""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillContext, SkillResult


def _node_owner() -> str:
    try:
        from axiom.vega.federation.identity import load_identity

        ident = load_identity()
    except Exception:  # noqa: BLE001 - no node identity is a normal state
        return ""
    return (ident.owner if ident is not None else "") or ""


def _resolve_owner(explicit: str | None) -> str:
    if explicit:
        return explicit
    try:
        from axiom.memory.session_capture import resolve_principal_id

        return resolve_principal_id(None)
    except ValueError:
        return _node_owner()


def fold_identities_skill(params: dict[str, Any], ctx: SkillContext | None) -> SkillResult:
    from axiom.memory.identity_fold import fold_identities, undo_fold

    composition = params.get("composition")
    # The install's own ledger is personal by construction; a ledger handed in by a
    # caller is treated as shared unless the caller says otherwise.
    personal = bool(params.get("personal", composition is None))
    if composition is None:
        from axiom.extensions.builtins.memory.cli import _build_default_composition

        composition = _build_default_composition()

    if params.get("undo"):
        run_id = str(params["undo"])
        return SkillResult(ok=True, value={"undo": run_id, "restored": undo_fold(composition, run_id)})

    owner = _resolve_owner(params.get("owner"))
    if not owner:
        return SkillResult(ok=True, value={"skipped": "no owner: pin memory.default_principal"})

    only = params.get("only")
    report = fold_identities(
        composition,
        owner=owner,
        personal=personal,
        dry_run=bool(params.get("dry_run", False)),
        only=list(only) if only else None,
    )
    return SkillResult(ok=True, value=report.to_dict())


__all__ = ["fold_identities_skill"]
