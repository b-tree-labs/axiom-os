# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The Corral read skills (ADR-056; spec-model-corral section 11). One each for the CLI and MCP.

* ``corral.list``: records, filtered by kind, record type and state.
* ``corral.show``: one revision with its state and transitions.
* ``corral.kinds``: the kinds records may be registered under.
* ``corral.lookup``: the one lookup; writes its receipt and nothing else.

Registration, transitions, bundle import and node approval are not here: they are a person's
acts and are never projected as agent tools (spec section 11, CR-I2).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from axiom.infra.skills import SkillContext, SkillRegistry, SkillResult, SkillSpec, default_registry

from .. import lookup as lookup_mod
from .. import receipts, refs
from ..errors import Refused
from ..sources import Catalog, default_catalog

_SURFACES = ("cli", "mcp", "agent_tool", "skill_md")
_catalog: Callable[[], Catalog] = default_catalog


def set_catalog(factory: Callable[[], Catalog] | None) -> None:
    """Bind the catalog the skills read (tests); ``None`` restores the registered sources."""
    global _catalog
    _catalog = factory or default_catalog


def _summary(entry, src) -> dict[str, Any]:
    r = entry.revision
    return {"ref": r.ref, "record_type": r.record_type, "kind": r.kind, "title": r.title, "state": entry.state(),
            "labels": list(r.labels), "source": r.source, "read_from": src.name}


def list_records(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    cat = _catalog()
    try:
        limit = max(1, min(int(params.get("limit") or 200), 1000))
    except (TypeError, ValueError):
        limit = 200
    rows = cat.find(kind=params.get("kind") or None, record_type=params.get("record_type") or None,
                    state=params.get("state") or None, name=params.get("name") or None)
    return SkillResult(value={"records": [_summary(e, s) for e, s in rows[:limit]], "count": len(rows),
                              "problems": list(cat.problems)})


def show(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    ref = str(params.get("ref") or "").strip()
    try:
        refs.parse(ref)
    except Refused as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    cat = _catalog()
    hit = cat.get(ref)
    if hit is None:
        return SkillResult(ok=False, errors=[f"no record {ref} in any source read here"])
    entry, src = hit
    return SkillResult(value={"revision": entry.revision.to_dict(), "state": entry.state(),
                              "transitions": [t.to_dict() for t in entry.transitions],
                              "read_from": {"source": src.name, "verified": bool(src.verified)}})


def kinds(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    return SkillResult(value={"kinds": [k.summary() for k in _catalog().kinds.all()]})


def _tuple(value: Any) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        return tuple(v.strip() for v in value.split(",") if v.strip())
    return tuple(str(v) for v in value)


def _request(params: dict[str, Any]) -> lookup_mod.RankedRequest | lookup_mod.StrictRequest:
    kind = str(params.get("kind") or "").strip()
    if not kind:
        raise ValueError("name the kind: kind is required")
    if "body" in params:
        body = params.get("body")
        if not isinstance(body, dict):
            raise ValueError("body is an object: the request the strict kind defines")
        return lookup_mod.StrictRequest(kind=kind, body=body)
    need = params.get("need") or {}
    return lookup_mod.RankedRequest(
        kind=kind,
        need=lookup_mod.Need(model_class=str(need.get("model_class") or params.get("model_class") or ""),
                             capabilities=_tuple(need.get("capabilities", params.get("capabilities"))),
                             context_tokens=int(need.get("prompt_size") or params.get("prompt_size") or 0),
                             output_tokens=int(need.get("output_size") or params.get("output_size") or 0)),
        labels=_tuple(params.get("labels")), local_only=bool(params.get("local_only")),
        deadline_ms=params.get("deadline_ms"), budget_usd=params.get("budget_usd"),
        conversation_key=params.get("conversation_key"))


def _local_only_declared() -> bool:
    try:
        from axiom.llm import local_only

        return local_only.active()
    except Exception:  # noqa: BLE001 - an unreadable declaration reads as declared (ADR-293)
        return True


def lookup(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    try:
        req = _request(params)
    except (TypeError, ValueError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    local = bool(params.get("local_only")) or _local_only_declared()
    mode = lookup_mod.Mode(local_only=local, air_gapped=bool(params.get("air_gapped")))
    state_dir = Path(ctx.state_dir) if ctx is not None and getattr(ctx, "state_dir", None) else None
    try:
        out = lookup_mod.lookup(req, catalog=_catalog(), sink=receipts.default_sink(state_dir), mode=mode,
                                extra_request=params)
    except ValueError as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    return SkillResult(value=out.to_dict(), actions_taken=[f"receipt {out.receipt}"])


SPECS = (
    SkillSpec(
        name="corral.list", fn=list_records,
        description="List the records Corral can run: trained models, input models, codes, execution targets and "
                    "recipes, with each revision's lifecycle state.",
        inputs={"kind": "optional: a kind id, e.g. axiom:llm-endpoint", "record_type": "optional: one record type",
                "state": "optional: candidate, verified, validated, staged, superseded or withdrawn",
                "name": "optional: a record name", "limit": "optional: most rows (default 200)"},
        side_effects=False, idempotent=True, surfaces=_SURFACES, risk="read", cost_class="lookup", requires=(),
    ),
    SkillSpec(
        name="corral.show", fn=show,
        description="Show one revision by ref (corral:<name>@<revision>): its fields, artifact pointers, state and "
                    "transitions, and the source it was read from.",
        inputs={"ref": "corral:<name>@<revision> (required)"},
        side_effects=False, idempotent=True, surfaces=_SURFACES, risk="read", cost_class="lookup", requires=(),
    ),
    SkillSpec(
        name="corral.kinds", fn=kinds,
        description="List the kinds Corral records may be registered under, with each kind's record types, lookup "
                    "policy, artifact roles and schema version.",
        inputs={}, side_effects=False, idempotent=True, surfaces=_SURFACES, risk="read", cost_class="lookup",
        requires=(),
    ),
    SkillSpec(
        name="corral.lookup", fn=lookup,
        description="The one lookup. A ranked kind returns the survivors, the removals with reason codes, a ranking "
                    "and fallbacks; a strict kind selects, transitions or refuses. Writes one receipt, nothing else.",
        inputs={"kind": "the kind id (required)", "model_class": "ranked: the class asked for",
                "capabilities": "ranked: needed capabilities, comma-separated",
                "prompt_size": "ranked: prompt size, in tokens", "labels": "the request's labels, comma-separated",
                "local_only": "true to run in local-only mode", "budget_usd": "ranked: the budget left",
                "body": "strict: the request body the kind defines (for a trained model: configuration, quantities, "
                        "rung; for an execution target: the workload's needs)"},
        side_effects=True, idempotent=False, surfaces=_SURFACES, risk="reversible-write", cost_class="lookup",
        requires=(),
    ),
)


def bind(registry: SkillRegistry) -> list[str]:
    names = []
    for spec in SPECS:
        if not registry.has(spec.name):
            registry.register_skill(spec, mutating=spec.risk != "read")
        names.append(spec.name)
    return names


register = bind


def bind_default() -> SkillRegistry:
    registry = default_registry()
    bind(registry)
    return registry


__all__ = ["SPECS", "bind", "bind_default", "kinds", "list_records", "lookup", "register", "set_catalog", "show"]
