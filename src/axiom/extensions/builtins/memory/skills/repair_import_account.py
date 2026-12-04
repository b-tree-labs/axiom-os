# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``memory.repair-import-account`` skill: re-home imports stamped ``local``.

Imports that named no account recorded the placeholder ``local``. Recall asks as the
person, and the serving gate refuses a fragment from another account, so those
memories were never served. Re-importing them under the person's account did not
help on its own: duplicate handling then folded each new copy into the old ``local``
copy (duplicate handling merges across sources by design, ADR-087 D3).

For one principal this repair:

1. reverses every merge that folded the principal's own copy into a ``local`` copy
   (:func:`axiom.memory.dedup.unmerge`, which restores the copy live and indexed);
2. retires each ``local`` copy whose source now has a live copy under the
   principal's account, through :meth:`CompositionService.forget` (the row is kept for
   audit and leaves the recall index).

A ``local`` copy with no owner copy is left live and reported: nothing is retired
without a replacement. Running it again changes nothing.
"""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

PLACEHOLDER = "local"
REASON = "re-homed to the owner's account (import account repair)"


def _live_fragments(composition: Any, principal: str) -> list:
    from axiom.memory.fragment import fragment_from_dict

    out = []
    for artifact in composition.artifact_registry.list(kind="fragment"):
        if artifact.deleted:
            continue
        frag = fragment_from_dict(artifact.data)
        if frag.provenance.principal_id == principal:
            out.append(frag)
    return out


def _origin_key(frag) -> tuple[str, str] | None:
    origin = frag.provenance.origin
    return None if origin is None else (origin.harness, origin.source_ref)


def repair_import_account(params: dict[str, Any], ctx: SkillContext | None) -> SkillResult:
    from axiom.memory import dedup

    composition = params.get("composition")
    principal = params.get("principal")
    if composition is None or not principal:
        return SkillResult(ok=False, value=None, errors=["composition and principal are required"])
    dry_run = bool(params.get("dry_run", False))

    live = _live_fragments(composition, principal)
    local_ids = {
        f.id
        for f in live
        if f.provenance.origin is not None and f.provenance.origin.account == PLACEHOLDER
    }

    # 1. Merges that folded the principal's own copy into a local copy.
    to_unmerge: list[str] = []
    for record in composition.artifact_registry.list(kind=dedup.MERGE_KIND):
        data = record.data or {}
        if record.deleted or data.get("principal") != principal:
            continue
        origin = data.get("origin") or {}
        if data.get("canonical_id") in local_ids and origin.get("account") == principal:
            to_unmerge.append(str(data.get("merged_id") or record.name))
    to_unmerge = sorted(set(to_unmerge))

    unmerged = 0
    if not dry_run:
        for merged_id in to_unmerge:
            if dedup.unmerge(composition, merged_id):
                unmerged += 1
        live = _live_fragments(composition, principal)

    # 2. Local copies whose source has a live copy under the principal's account.
    owner_keys = {
        _origin_key(f)
        for f in live
        if f.provenance.origin is not None and f.provenance.origin.account == principal
    }
    if dry_run:  # the copies step 1 would restore
        merged_keys = set()
        for merged_id in to_unmerge:
            rows = composition.artifact_registry.find_by_name(
                "fragment", merged_id, include_deleted=True
            )
            if rows:
                from axiom.memory.fragment import fragment_from_dict

                merged_keys.add(_origin_key(fragment_from_dict(rows[-1].data)))
        owner_keys |= merged_keys
    local = [f for f in live if f.id in local_ids]
    retire = [f.id for f in local if _origin_key(f) in owner_keys]
    no_owner_copy = len(local) - len(retire)

    retired = 0
    if not dry_run and retire:
        result = composition.forget(
            retire, requester=principal, agent="memory.repair-import-account", reason=REASON
        )
        retired = len(result.forgotten)

    value: dict[str, Any] = {"principal": principal, "dry_run": dry_run, "local_copies": len(local),
                             "no_owner_copy": no_owner_copy}  # fmt: skip
    if dry_run:
        value.update(would_unmerge=len(to_unmerge), would_retire=len(retire))
    else:
        value.update(unmerged=unmerged, retired=retired)
    return SkillResult(ok=True, value=value)


__all__ = ["repair_import_account"]
