# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0

"""Memory skill functions (ADR-056).

Each ``axi memory`` verb should resolve to a skill fn of shape
``(params, ctx) -> SkillResult`` here, with the CLI handler a thin wrapper.
Extracted so far: ``forget``, ``export``/``import`` (P0), ``absorb``,
``conflicts_list``, ``dedup_recluster`` (P2). The remaining verbs still
live inline in ``cli.py`` and migrate over time.
"""

from axiom.infra.skills import SkillRegistry, SkillSpec

from .absorb import absorb
from .conflicts_list import conflicts_list
from .dedup_recluster import dedup_recluster
from .export_bundle import export_bundle
from .forget import forget
from .import_bundle import import_bundle
from .port import port
from .reindex_recall import reindex_recall



def bind(registry: SkillRegistry) -> list[str]:
    """Register the skills the memory extension's schedule runs (the scheduler host calls this)."""
    from .fold_identities import fold_identities_skill

    bound: list[str] = []
    if not registry.has("memory.fold_identities"):
        registry.register_skill(
            SkillSpec(
                name="memory.fold_identities",
                fn=fold_identities_skill,
                description=("Fold other spellings of the owner's name into it in the personal ledger; "
                             "report spellings that need a person's decision"),
                inputs={"dry_run": "bool", "only": "list of spellings", "owner": "str", "undo": "run id"},
                side_effects=True,
                idempotent=True,
                surfaces=("cli",),
                # Every run is recorded and `--undo <run>` restores it.
                risk="reversible-write",
                requires=(),
            ),
            mutating=True,
        )
        bound.append("memory.fold_identities")
    return bound


__all__ = [
    "absorb",
    "bind",
    "conflicts_list",
    "dedup_recluster",
    "export_bundle",
    "forget",
    "import_bundle",
    "port",
    "reindex_recall",
]
