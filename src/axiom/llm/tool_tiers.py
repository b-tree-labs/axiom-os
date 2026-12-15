# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The tier of what a tool returns, by rule (ADR-20261202-2240 D4).

Each tool declares one of three tiers, on its ``ToolDef`` (``returns_tier``) or by a rule here:

- ``public``: pure computation, or the node's own state that is not controlled;
- ``passthrough``: the tool reads labelled stores and its result carries its sources' labels;
- ``export_controlled``: its output is controlled by construction.

Whatever the declaration, labels found in a result (an ``access_tier``, a ``classification``, a library
``ec`` hold or ``ec_label``) are sources of the call (:func:`note_result`); a controlled one taints the
session. On a node in the export-control tier an undeclared tool's result is ``unknown``, so the call stays
local, and the gap is logged once per tool (a warning, and a line in ``<state>/routing/undeclared_tools.jsonl``)
so it gets declared. Off the tier an undeclared tool changes nothing.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

PUBLIC = "public"
PASSTHROUGH = "passthrough"
CONTROLLED = "export_controlled"
TIERS = frozenset({PUBLIC, PASSTHROUGH, CONTROLLED})

#: (tool-name glob, tier). First match wins. Built-in chat tools, the web app's view tools, the bound
#: node's data tools, the setup verbs and the namespaces of the stores that carry labels.
RULES: tuple[tuple[str, str], ...] = (
    # Pure computation, or the node's own uncontrolled state.
    ("discover_verbs", PUBLIC),
    ("verify_prediction", PUBLIC),
    ("ui_*", PUBLIC),
    ("binding__status", PUBLIC),
    ("doctor__run", PUBLIC),
    ("update__*", PUBLIC),
    # Writes that answer with a status, not content.
    ("write_file", PUBLIC),
    ("write_inbox_note", PUBLIC),
    ("doc_publish", PUBLIC),
    ("email_send", PUBLIC),
    ("agent_stop_task", PUBLIC),
    # Reads of stores and files: their labels pass through (read_file notes an enclave path itself).
    ("read_file", PASSTHROUGH),
    ("list_files", PASSTHROUGH),
    ("search_docs", PASSTHROUGH),
    ("query_docs", PASSTHROUGH),
    ("doc_*", PASSTHROUGH),
    ("list_providers", PASSTHROUGH),
    ("plane_status", PASSTHROUGH),
    ("email_*", PASSTHROUGH),
    ("review_*", PASSTHROUGH),
    ("agent_*", PASSTHROUGH),
    ("delegate_to_agent", PASSTHROUGH),  # the delegate's own reads join this turn (ADR-20261202-2240 D5)
    ("data__*", PASSTHROUGH),
    ("rag__*", PASSTHROUGH),
    ("library__*", PASSTHROUGH),
)

_EC_WORDS = frozenset({"export_controlled", "export-controlled", "ec", "controlled"})
_MAX_NODES = 5000


def declared_tier(name: str, declared: str | None = None) -> str | None:
    """The tier ``name`` declares: its own ``declared`` value, else the first matching rule, else None."""
    if declared in TIERS:
        return declared
    for pattern, tier in RULES:
        if fnmatch.fnmatchcase(name, pattern):
            return tier
    return None


def _labels_in(result: Any) -> list[tuple[str, str]]:
    """``(label, by)`` for every label found in a result, by walking it (bounded). Never the values."""
    from axiom.llm.provenance import label_of

    found: list[tuple[str, str]] = []
    stack = [result]
    seen = 0
    while stack and seen < _MAX_NODES:
        node = stack.pop()
        seen += 1
        if isinstance(node, dict):
            if "access_tier" in node or "classification" in node:
                tier = node.get("access_tier")
                cls = node.get("classification")
                if isinstance(tier, str | type(None)) and isinstance(cls, str | type(None)):
                    found.append((label_of(tier, cls), "stored"))
            ec = node.get("ec")
            if isinstance(ec, dict) and ec.get("verdict") == "held":
                found.append((CONTROLLED, "rule:library-ec-hold"))
            ec_label = node.get("ec_label")
            if isinstance(ec_label, dict) and str(ec_label.get("value") or "").lower() in _EC_WORDS:
                found.append((CONTROLLED, "rule:library-ec-hold"))
            stack.extend(v for v in node.values() if isinstance(v, dict | list))
        elif isinstance(node, list):
            stack.extend(v for v in node if isinstance(v, dict | list))
    return found


_gap_lock = threading.Lock()
_gaps_logged: set[str] = set()


def reset_for_tests() -> None:
    _gaps_logged.clear()


def gap_file() -> Path:
    from axiom.infra.paths import get_platform_state_dir

    return get_platform_state_dir() / "routing" / "undeclared_tools.jsonl"


def _log_gap(name: str) -> None:
    with _gap_lock:
        if name in _gaps_logged:
            return
        _gaps_logged.add(name)
    _log.warning(
        "Tool %r declares no result tier, so on this export-control node its results keep the call local. "
        "Declare it (ToolDef.returns_tier, or a rule in axiom.llm.tool_tiers) (ADR-20261202-2240).", name,
    )
    try:
        path = gap_file()
        known = set()
        if path.exists():
            known = {json.loads(x).get("tool") for x in path.read_text().splitlines() if x.strip()}
        if name not in known:
            from axiom.infra.state import locked_append_jsonl

            locked_append_jsonl(path, {"tool": name, "first_seen": datetime.now(UTC).isoformat()})
    except Exception:  # noqa: BLE001 - the warning stands; the record is a convenience
        _log.debug("undeclared tool record not written", exc_info=True)


def note_result(name: str, result: Any, *, declared: str | None = None) -> None:
    """Note a tool's result as sources of the running call (ADR-20261202-2240 D4)."""
    from axiom.llm import provenance

    ref = provenance.ref_of(f"tool:{name}")
    for label, by in _labels_in(result):
        provenance.note("tool", ref, label, by=by)
    tier = declared_tier(name, declared)
    if tier == CONTROLLED:
        provenance.note("tool", ref, CONTROLLED, by=f"rule:tool:{name}")
    elif tier in (PUBLIC, PASSTHROUGH):
        provenance.note("tool", ref, PUBLIC, by=f"rule:tool:{name}")
    elif provenance.prove_public_tier():
        provenance.note("tool", ref, "unknown", by="undeclared")
        _log_gap(name)


__all__ = ["CONTROLLED", "PASSTHROUGH", "PUBLIC", "RULES", "declared_tier", "gap_file", "note_result"]
