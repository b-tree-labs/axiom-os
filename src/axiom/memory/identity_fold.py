# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Fold a person's other spellings of their name into their name, without asking.

:mod:`axiom.memory.identity_drift` finds the condition: memories owned by a second
spelling of the same person (a work address, a personal address, a machine handle,
a malformed value), present and signed and never recalled, because recall reads the
owner's corpus and the read check admits the owner. Reporting it left the person to
repair it, and nobody did.

This repairs it on its own where that is safe, and asks only where it is not.

**When it folds without asking.** A personal ledger holds one person's memory: every
row in it was written by their own install, acting for them. A spelling there that
holds a small share of the ledger (under a quarter, the same line drift detection
draws between an accident and a second user) is that person under another name.

**When it asks instead.** A shared ledger (a class, a team) holds several people, so
no spelling in it is folded by rule. Neither is a spelling large enough to be a
second person. Both are reported as needing a decision, and an explicit merge of a
named spelling (``only``) carries that decision out. Principals that are not people
are never touched.

**What a fold changes.** The owner, and nothing else. Each memory is written again
under the same id with the ownership moved and a fresh signature (the signature
covers ownership, so editing the field alone would break it), and the old row is
retired with a reason naming the run, kept for audit. Provenance, including who
wrote it, is never rewritten. Every fold is recorded and can be undone by run id.
"""

from __future__ import annotations

import dataclasses
import uuid
from dataclasses import dataclass, field
from typing import Any

from .identity_drift import MINORITY_SHARE, NON_HUMAN_PRINCIPALS

_AGENT = "memory.fold-identities"
_REASON_PREFIX = "identity fold"


def _owner_key(data: dict) -> str:
    master = (data.get("ownership") or {}).get("master")
    return master or (data.get("provenance") or {}).get("principal_id", "") or ""


@dataclass
class FoldReport:
    """What one run folded (or would fold), and what it left for a person."""

    run_id: str
    owner: str
    dry_run: bool
    folded: dict[str, int] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    needs_decision: list[str] = field(default_factory=list)
    recall_index_failures: int = 0

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def owner_counts(composition) -> dict[str, int]:
    """Live memories per owner, across the whole ledger."""
    counts: dict[str, int] = {}
    for art in composition.artifact_registry.list(kind="fragment"):
        key = _owner_key(art.data or {})
        counts[key] = counts.get(key, 0) + 1
    return counts


def plan_fold(
    counts: dict[str, int], *, owner: str, personal: bool, only: list[str] | None = None
) -> tuple[dict[str, str], list[str]]:
    """Which spellings to fold into ``owner`` (with the reason), and which to ask about."""
    human = {k: v for k, v in counts.items() if k and k not in NON_HUMAN_PRINCIPALS}
    total = sum(human.values()) or 1
    fold: dict[str, str] = {}
    ask: list[str] = []
    for spelling, n in sorted(human.items(), key=lambda kv: -kv[1]):
        if spelling == owner:
            continue
        if only is not None:
            if spelling in only:
                fold[spelling] = "named in an explicit merge"
            continue
        if not personal:
            ask.append(spelling)
        elif n / total < MINORITY_SHARE:
            fold[spelling] = "minority spelling in the owner's personal ledger"
        else:
            ask.append(spelling)
    return fold, ask


def fold_identities(
    composition,
    *,
    owner: str,
    personal: bool,
    dry_run: bool = False,
    only: list[str] | None = None,
) -> FoldReport:
    """Fold the spellings :func:`plan_fold` selects into ``owner``. Idempotent."""
    from .attest import sign_fragment
    from .fragment import fragment_from_dict
    from .ownership import new_ownership

    report = FoldReport(run_id=f"fold-{uuid.uuid4().hex[:12]}", owner=owner, dry_run=dry_run)
    fold, report.needs_decision = plan_fold(
        owner_counts(composition), owner=owner, personal=personal, only=only
    )
    report.reasons = dict(fold)
    if not fold:
        return report

    registry = composition.artifact_registry
    for art in registry.list(kind="fragment"):
        spelling = _owner_key(art.data or {})
        if spelling not in fold:
            continue
        report.folded[spelling] = report.folded.get(spelling, 0) + 1
        if dry_run:
            continue

        frag = fragment_from_dict(art.data)
        own = frag.ownership or new_ownership(master=frag.provenance.principal_id)
        moved = dataclasses.replace(
            frag, ownership=dataclasses.replace(own, master=owner), signature=None
        )
        if composition.signing_keypair is not None:
            moved = sign_fragment(moved, composition.signing_keypair)

        # The new row first, so the memory is never absent; reads take the one live row.
        registry.register(
            kind="fragment", name=frag.id, data=moved.to_dict(),
            metadata={"identity_fold": report.run_id, "replaces": art.id},
        )
        registry.delete(
            art.id, reason=f"{_REASON_PREFIX} {report.run_id}: owner {spelling} -> {owner}"
        )
        composition.audit_log.record(
            entry_type="identity_fold",
            principal_id=owner,
            agent_id=_AGENT,
            fragment_id=frag.id,
            outcome="ok",
            run_id=report.run_id,
            from_owner=spelling,
            reason=fold[spelling],
        )
        if composition.recall_index is not None:
            try:
                composition.recall_index.evict(frag.id, spelling)
                composition.recall_index.index_fragment(moved)
            except Exception:  # noqa: BLE001 - the projection is rebuildable (memory reindex)
                report.recall_index_failures += 1
    return report


def undo_fold(composition, run_id: str) -> int:
    """Put back every memory a fold run moved. Returns how many were restored."""
    from .fragment import fragment_from_dict

    registry = composition.artifact_registry
    rows = registry.list(kind="fragment", include_deleted=True)
    by_id = {a.id: a for a in rows}
    restored = 0
    for art in rows:
        if art.deleted or (art.metadata or {}).get("identity_fold") != run_id:
            continue
        original = by_id.get((art.metadata or {}).get("replaces", ""))
        if original is None:
            continue
        registry.register(
            kind="fragment", name=art.name, data=original.data,
            metadata={"identity_fold_undone": run_id},
        )
        registry.delete(art.id, reason=f"{_REASON_PREFIX} {run_id} undone")
        moved, back = fragment_from_dict(art.data), fragment_from_dict(original.data)
        composition.audit_log.record(
            entry_type="identity_fold_undone",
            principal_id=_owner_key(original.data or {}),
            agent_id=_AGENT,
            fragment_id=art.name,
            outcome="ok",
            run_id=run_id,
        )
        if composition.recall_index is not None:
            try:
                composition.recall_index.evict(moved.id, _owner_key(art.data or {}))
                composition.recall_index.index_fragment(back)
            except Exception:  # noqa: BLE001 - the projection is rebuildable (memory reindex)
                pass
        restored += 1
    return restored


__all__ = ["FoldReport", "fold_identities", "owner_counts", "plan_fold", "undo_fold"]
