# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Apply the labelling rules to what is already indexed, once, and record the labeller (ADR-20261202-2240 D7).

For every stored document the labeller (``axiom.llm.labeller``) is asked what its label is by rule, given
the label it already has. The outcome is one of:

- ``tighten``: a rule is stricter than the stored label; apply writes the rule's label and its id;
- ``record``: the label stands but no labeller is recorded; apply records the one that applies
  (``rule:default-public`` for an unlabelled public document, ``unrecorded`` for a label nobody recorded);
- ``unchanged``: nothing to do.

It never loosens: the stored label is one of the labeller's inputs and the strictest wins. The report is
counts only, by outcome, by rule and by corpus; it names no path.
"""

from __future__ import annotations

from typing import Any

from axiom.llm import labeller

OUTCOMES = ("tighten", "record", "unchanged")


def _rank(tier: str) -> int:
    """Severity; a tier the labeller does not order counts as the strictest (it is not public)."""
    return labeller.SEVERITY.index(tier) if tier in labeller.SEVERITY else len(labeller.SEVERITY)


def _decide(row: dict[str, Any]) -> tuple[str, labeller.Label]:
    stored_tier = row.get("access_tier") or "public"
    stored_cls = row.get("classification") or "unclassified"
    declared = not (stored_tier == "public" and stored_cls in ("", "unclassified", "public"))
    found = labeller.label(
        labeller.Provenance(
            path=row["source_path"], rel_path=row["source_path"], corpus=row["corpus"],
            connector=(row.get("data_source") or "") if row.get("data_source") not in (None, "", "local") else "",
            stored_tier=stored_tier if declared else None,
            stored_classification=stored_cls if declared else None,
            stored_by=row.get("labelled_by") or (labeller.UNRECORDED if declared else None),
        ),
        at_use=True,  # a backfill runs outside any workspace's ingest
    )
    if _rank(found.tier) > _rank(stored_tier):
        return "tighten", found
    if not row.get("labelled_by"):
        return "record", found
    return "unchanged", found


def run(store: Any, *, corpus: str | None = None, apply: bool = False) -> dict[str, Any]:
    """Plan (and with ``apply``, write) the backfill over ``store``. Counts only."""
    counts = dict.fromkeys(OUTCOMES, 0)
    by_rule: dict[str, int] = {}
    by_corpus: dict[str, dict[str, int]] = {}
    written = {"tightened": 0, "recorded": 0}
    for row in store.documents_for_labelling(corpus):
        outcome, found = _decide(row)
        counts[outcome] += 1
        if outcome != "unchanged":
            by_rule[found.by] = by_rule.get(found.by, 0) + 1
        per = by_corpus.setdefault(row["corpus"], dict.fromkeys(OUTCOMES, 0))
        per[outcome] += 1
        if not apply:
            continue
        if outcome == "tighten":
            store.set_document_labels(
                row["source_path"], row["corpus"], access_tier=found.tier,
                classification=found.classification, labelled_by=found.by,
            )
            written["tightened"] += 1
        elif outcome == "record":
            store.record_labeller(row["source_path"], row["corpus"], found.by)
            written["recorded"] += 1
    report: dict[str, Any] = {
        "applied": apply, "counts": counts, "by_rule": by_rule, "by_corpus": by_corpus,
    }
    if apply:
        report["written"] = written
    return report


__all__ = ["OUTCOMES", "run"]
