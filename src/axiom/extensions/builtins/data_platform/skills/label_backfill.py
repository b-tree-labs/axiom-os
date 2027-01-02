# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``data.label_backfill`` — apply the labelling rules to what is already indexed, and record the labeller.

ADR-20261202-2240 D7. **Dry run by default:** the report counts, by outcome, rule and corpus, how many documents would
tighten, how many only need their labeller recorded, and how many are unchanged; it names no path.
``--apply`` writes the tightenings and the labellers. It never loosens a label.
"""

from __future__ import annotations

from typing import Any

from axiom.governance.classification import Classification
from axiom.infra.skills import SkillContext, SkillResult

from .. import _authz


def _open_store(params: dict[str, Any]):
    from axiom.rag.store import RAGStore

    from .._dsn import resolve_write_dsn

    dsn = resolve_write_dsn(params, env_name=params.get("rag_dsn_env"))
    if not dsn:
        return None
    store = RAGStore(dsn)
    store.connect()
    return store


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Params: ``corpus`` (optional: one corpus), ``apply``, ``dsn``."""
    from axiom.rag import label_backfill
    from axiom.rag.store import SchemaChangeRefused

    try:
        store = _open_store(params)
    except SchemaChangeRefused as exc:  # a read-only role: one sentence naming the setting (#2100)
        return SkillResult(ok=False, errors=[str(exc)])
    if store is None:
        return SkillResult(ok=False, errors=["no RAG DSN (set DP1_RAG_DSN)"])
    corpus = params.get("corpus") or None
    apply = bool(params.get("apply"))
    try:
        if apply:
            with _authz.action(
                verb="label_backfill",
                resource=f"rag://{corpus or '*'}",
                classification=Classification.INTERNAL,
                actor=params.get("actor"),
            ):
                report = label_backfill.run(store, corpus=corpus, apply=True)
        else:
            report = label_backfill.run(store, corpus=corpus)
    finally:
        close = getattr(store, "close", None)
        if close:
            close()
    c = report["counts"]
    actions = [f"{c['tighten']} would tighten, {c['record']} need a labeller recorded, {c['unchanged']} unchanged"]
    if apply:
        w = report["written"]
        actions.append(f"tightened {w['tightened']} documents and recorded {w['recorded']} labellers")
    else:
        actions.append("dry run: nothing written (pass --apply to write the tightenings and labellers)")
    return SkillResult(ok=True, value=report, actions_taken=actions)


__all__ = ["run"]
