# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The automatic tier labeller: public unless a rule or a person tags export control (ADR-20261202-2240).

Every source is labelled by rule from its provenance, at ingest and again at use. Rules only tighten, the
strictest wins, and every label names its labeller (``rule:<id>``, a person, ``stored`` for a label read
back from a store, or ``unrecorded``), so a default is distinguishable from a declaration.

Built-in rules: ``enclave-path``, ``ec-workspace`` (at ingest only), ``library-ec-hold``, ``data-tier``,
``tainted-session``; then the node-local ``[[label]]`` rules (``node-rule:<id>``); then the stored label;
then ``default-public``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

PUBLIC = "public"
CONTROLLED = "export_controlled"
DEFAULT = "rule:default-public"
UNRECORDED = "unrecorded"

#: Least to most restrictive; the strictest label wins.
SEVERITY = ("public", "course", "institutional", "classified", CONTROLLED)
_EC_WORDS = frozenset({"export_controlled", "export-controlled", "ec", "controlled"})


@dataclass(frozen=True)
class Provenance:
    """Where a source came from. Every field is optional; the labeller uses what it is given."""

    path: str | None = None
    #: The path a rule's glob is matched against (repository- or corpus-relative); ``path`` when blank.
    rel_path: str = ""
    corpus: str = ""
    repo: str = ""
    connector: str = ""
    data_tier: str = ""
    library: dict[str, Any] | None = None
    session_tainted: bool = False
    stored_tier: str | None = None
    stored_classification: str | None = None
    stored_by: str | None = None


@dataclass(frozen=True)
class Label:
    tier: str
    classification: str
    by: str
    at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @property
    def is_public(self) -> bool:
        return self.tier == PUBLIC


def _rank(tier: str) -> int:
    return SEVERITY.index(tier) if tier in SEVERITY else len(SEVERITY) - 1


def _library_ec(lib: dict[str, Any] | None) -> bool:
    if not lib:
        return False
    if (lib.get("ec") or {}).get("verdict") == "held":
        return True
    value = str((lib.get("ec_label") or {}).get("value") or "").lower()
    return value in _EC_WORDS


def _stored(p: Provenance) -> tuple[str, str] | None:
    tier = (p.stored_tier or "").strip().lower()
    cls = (p.stored_classification or "").strip().lower()
    if not tier and not cls:
        return None
    if tier in _EC_WORDS or cls in _EC_WORDS:
        return CONTROLLED, CONTROLLED
    return (tier or PUBLIC), (cls or "unclassified")


def label(p: Provenance, *, at_use: bool = False) -> Label:
    """The label ``p`` gets by rule. ``at_use`` skips the ingest-only rules (a local-only workspace)."""
    from axiom.llm import enclave

    candidates: list[tuple[str, str, str]] = []  # (tier, classification, by)

    if p.path and enclave.is_enclave_path(p.path):
        candidates.append((CONTROLLED, CONTROLLED, "rule:enclave-path"))
    if not at_use:
        from axiom.llm import local_only

        if local_only.active():
            candidates.append((CONTROLLED, CONTROLLED, "rule:ec-workspace"))
    if _library_ec(p.library):
        candidates.append((CONTROLLED, CONTROLLED, "rule:library-ec-hold"))
    if (p.data_tier or "").strip().lower() in _EC_WORDS:
        candidates.append((CONTROLLED, CONTROLLED, "rule:data-tier"))
    if p.session_tainted:
        candidates.append((CONTROLLED, CONTROLLED, "rule:tainted-session"))
    for rule in enclave.load().label_rules:
        if rule.matches(connector=p.connector, corpus=p.corpus, repo=p.repo, path=p.rel_path or str(p.path or "")):
            cls = CONTROLLED if rule.tier == CONTROLLED else "unclassified"
            candidates.append((rule.tier, cls, f"rule:node-rule:{rule.id}"))
    stored = _stored(p)
    if stored is not None:
        candidates.append((stored[0], stored[1], p.stored_by or UNRECORDED))

    if not candidates:
        return Label(PUBLIC, "unclassified", DEFAULT)
    # Strictest wins; among equals the first (rules before the stored label) names it.
    best = max(candidates, key=lambda c: _rank(c[0]))
    return Label(best[0], best[1], best[2])


__all__ = ["CONTROLLED", "DEFAULT", "Label", "PUBLIC", "Provenance", "SEVERITY", "UNRECORDED", "label"]
