# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``memory.migrate-legacy-ledger`` skill: carry a pre-Postgres ledger file into the live ledger.

ADR-174 moved the memory ledger to Postgres and named the importer for existing local
files as follow-up work: data created under SQLite is migrated, not stranded. This is that
importer for the memory ledger (``artifacts.db``).

Each live fragment row is registered in the live ledger unchanged, under the same fragment
id and with the same provenance, as a bundle import re-homes a fragment
(:mod:`.import_bundle`): provenance is immutable, so nothing is re-written or re-dated.
Every row is audited (``legacy_migrated``) and projected into the recall index.

Left behind, and counted:

- a row whose fragment id the live ledger already holds, in any state, so a fragment the
  owner has since forgotten is never brought back, and a second run changes nothing;
- a hollow conversation capture (neither side of the turn; nothing to recall);
- an import stamped with the placeholder account ``local``: those came from a harness's own
  files, and re-running the import from the source records the person's account.

The source file is only read. Point it at a copy if anything might still write to it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

_AGENT = "memory.migrate-legacy-ledger"
PLACEHOLDER_ACCOUNT = "local"


def _open_source(path: Path):
    from axiom.artifacts.registry import ArtifactRegistry, SQLiteBackend

    return ArtifactRegistry(backend=SQLiteBackend(path))


def migrate_legacy_ledger(params: dict[str, Any], ctx: SkillContext | None) -> SkillResult:
    from axiom.memory.fragment import fragment_from_dict
    from axiom.memory.session_capture import is_hollow_content

    composition = params.get("composition")
    source_raw = params.get("source")
    if composition is None or not source_raw:
        return SkillResult(ok=False, value=None, errors=["composition and source are required"])
    source = Path(str(source_raw)).expanduser()
    if not source.is_file():
        return SkillResult(ok=False, value=None, errors=[f"legacy ledger not found: {source}"])
    principal = params.get("principal") or None
    dry_run = bool(params.get("dry_run", False))

    present = {
        a.name for a in composition.artifact_registry.list(kind="fragment", include_deleted=True)
    }

    counts = {"source_live": 0, "already_present": 0, "skipped_hollow": 0, "skipped_placeholder_import": 0,
              "skipped_other_principal": 0, "unreadable": 0}  # fmt: skip
    to_write = []
    for artifact in _open_source(source).list(kind="fragment"):
        if artifact.deleted:
            continue
        counts["source_live"] += 1
        data = artifact.data or {}
        if artifact.name in present or data.get("id") in present:
            counts["already_present"] += 1
            continue
        try:
            fragment = fragment_from_dict(data)
        except Exception:  # noqa: BLE001 - a row the current schema cannot read is counted, not fatal
            counts["unreadable"] += 1
            continue
        if principal and fragment.provenance.principal_id != principal:
            counts["skipped_other_principal"] += 1
            continue
        if is_hollow_content(fragment.content):
            counts["skipped_hollow"] += 1
            continue
        origin = fragment.provenance.origin
        if origin is not None and origin.account == PLACEHOLDER_ACCOUNT:
            counts["skipped_placeholder_import"] += 1
            continue
        to_write.append(fragment)
        present.add(fragment.id)

    value: dict[str, Any] = {
        "source": str(source),
        "principal": principal,
        "dry_run": dry_run,
        **counts,
    }
    if dry_run:
        value["would_migrate"] = len(to_write)
        return SkillResult(ok=True, value=value)

    migrated = 0
    index_failures = 0
    for fragment in to_write:
        payload = fragment.to_dict()
        composition.artifact_registry.register(kind="fragment", name=fragment.id, data=payload)
        composition.audit_log.record(
            entry_type="legacy_migrated",
            principal_id=fragment.provenance.principal_id,
            agent_id=_AGENT,
            fragment_id=fragment.id,
            outcome="ok",
            source=str(source),
        )
        migrated += 1
        if composition.recall_index is not None:
            try:
                composition.recall_index.index_fragment(fragment)
            except Exception:  # noqa: BLE001 - the projection is rebuildable (memory reindex)
                index_failures += 1
    value.update(migrated=migrated, recall_index_failures=index_failures)
    return SkillResult(ok=True, value=value)


__all__ = ["migrate_legacy_ledger"]
