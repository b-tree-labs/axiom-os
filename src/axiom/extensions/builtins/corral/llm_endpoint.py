# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The LLM endpoint kind, ``axiom:llm-endpoint``, and its read adapter over the gateway's providers file.

The kind (spec-model-corral 3.2) extends two record types and is looked up with the ranked policy:

- a **trained model** record per model identity: the model id and its declared capabilities;
- an **execution target** record per configured endpoint: the entry kind (ADR-234 part 2), the
  tier, the price (absent means unpriced, never free), the attested group, and the **cache
  profile** of ADR-272 D1, which is what the cache markers and the affinity key read. The profile
  sits on the endpoint because hosted and self-hosted endpoints of one model cache differently.

``legacy:llm-config`` reads the providers file (``llm-providers.toml``) read-only, as these
records. No file is rewritten and the gateway keeps reading the file itself. Each provider entry
becomes one trained-model and one execution-target record, ``staged``, with the file's hash as
the promotion evidence (spec 10.1). Keys the gateway does not read are read here only when they
are this kind's (``entry_kind``, ``attested``, ``cache_reports``, ``cache_scope``,
``cache_retention``).

Derived, never typed: the endpoint's ``reach`` (from where its address resolves, on the same
rules as ``axiom.llm.placement``), ``local_only_eligible``, and the measured group
(``measured``, ``quarantined``), which evaluations write and this adapter leaves empty.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import lifecycle, refs
from .kinds import KindRegistry, KindSpec, Role
from .lookup import Mode, Need, RankedRequest
from .records import Revision, build_revision
from .sources import Entry, MemorySource, register_kind, register_source, with_derived

log = logging.getLogger(__name__)

KIND = "axiom:llm-endpoint"
SOURCE = "legacy:llm-config"
ENTRY_KINDS = ("local", "site", "hosted", "hosted_gateway_under_agreement", "hosted_router", "peer")
TIERS = ("public", "private", "export_controlled", "any")
CACHE_MODES = ("none", "automatic", "marked")

_PRICE = {"type": "object", "properties": {"input_per_1k_usd": {"type": "number", "minimum": 0},
                                           "output_per_1k_usd": {"type": "number", "minimum": 0}},
          "required": ["input_per_1k_usd", "output_per_1k_usd"]}
#: ADR-272 D1, field for field. ``markers`` is the marker format when ``mode`` is ``marked``.
CACHE_PROFILE_SCHEMA = {"type": "object", "required": ["mode", "reports"], "properties": {
    "mode": {"enum": list(CACHE_MODES)},
    "markers": {"type": ["string", "null"]},
    "min_prefix_tokens": {"type": "integer", "minimum": 0},
    "lifetimes": {"type": "object", "additionalProperties": {"type": "number", "minimum": 0}},
    "read_price": {"type": ["number", "null"], "minimum": 0},
    "affinity": {"type": "object", "required": ["where"], "properties": {
        "where": {"enum": ["body", "header", "slot", "none"]}, "field": {"type": ["string", "null"]}}},
    "reports": {"type": "string"},
    "scope": {"type": ["string", "null"]},
    "retention": {"type": ["string", "null"]}}}

TRAINED_MODEL_SCHEMA = {"type": "object", "required": ["model"], "properties": {
    "model": {"type": "string", "minLength": 1},
    "context_window": {"type": "integer", "minimum": 0},
    "max_output": {"type": "integer", "minimum": 0},
    "tool_use": {"enum": ["auto", "native", "shim", "none"]},
    "parallel_tools": {"type": "boolean"}, "structured_output": {"type": "boolean"}, "vision": {"type": "boolean"},
    "reasoning_effort": {"type": "string"}, "quantization": {"type": "string"}}}

EXECUTION_TARGET_SCHEMA = {"type": "object", "required": ["serves", "entry_kind", "tier", "cache_profile"],
                           "properties": {
    "serves": {"type": "string", "pattern": "^corral:"},
    "provider": {"type": "string", "minLength": 1},
    "provider_uid": {"type": "string"},
    "entry_kind": {"enum": list(ENTRY_KINDS)},
    "tier": {"enum": list(TIERS)},
    "routing_tags": {"type": "array", "items": {"type": "string"}},
    "priority": {"type": "integer"},
    "use_for": {"type": "array", "items": {"type": "string"}},
    "transport": {"type": "string"},
    "requires_vpn": {"type": "boolean"},
    "price": _PRICE,
    "attested": {"type": "object", "properties": {
        "regimes": {"type": "array", "items": {"type": "string"}}, "retention": {"type": "string"},
        "training_use": {"type": "boolean"}, "region": {"type": "string"},
        "onward_processors": {"type": "array", "items": {"type": "string"}}}},
    "cache_profile": CACHE_PROFILE_SCHEMA}}


def _admits(target: Revision, labels: tuple[str, ...]) -> bool:
    """The gateway's one tier rule (``tier_policy.admits``), per request label."""
    from axiom.llm.tier_policy import admits

    tier = str(target.kind_fields.get("tier") or "any")
    return all(admits(tier, label) for label in labels)


def _guard(tm: Revision, target: Revision, request: RankedRequest, mode: Mode) -> str | None:
    """ADR-234 part 3, the checks this slice can make from declared and derived fields."""
    if target.derived.get("quarantined"):
        return "quarantined"
    need: Need = request.need
    window = int(tm.kind_fields.get("context_window") or 0)
    if window and need.context_tokens + need.output_tokens > window:
        return "capability_need"
    if "tools" in need.capabilities and tm.kind_fields.get("tool_use") == "none":
        return "capability_need"
    if "vision" in need.capabilities and not tm.kind_fields.get("vision"):
        return "capability_need"
    if target.kind_fields.get("entry_kind") == "hosted_router" and any(lbl != "public" for lbl in request.labels):
        return "hosted_router"
    if request.budget_usd is not None and target.kind_fields.get("entry_kind") != "local":
        price = target.kind_fields.get("price")
        if not price:
            return "budget"  # unpriced is never free: an input that cannot be resolved removes the entry
        cost = (need.context_tokens * price["input_per_1k_usd"] + need.output_tokens * price["output_per_1k_usd"]) / 1000
        if cost > request.budget_usd:
            return "budget"
    return None


def _rank(pairs: list[tuple[Revision, Revision]], request: RankedRequest) -> list[tuple]:
    """The gateway's deterministic order (priority, then name), recorded as features (ADR-234 part 4)."""
    out = []
    for tm, t in pairs:
        prof = t.kind_fields.get("cache_profile") or {}
        priority = int(t.kind_fields.get("priority", 99))
        out.append((tm, t, float(-priority), {
            "priority": priority, "unmeasured": not t.derived.get("measured"),
            "priced": bool(t.kind_fields.get("price")), "cache_mode": prof.get("mode", "none"),
            # ADR-272 D7's warm-cache credit is read from the profile; an endpoint with no profile earns none.
            # The credit itself needs the conversation's cache state, which the gateway holds (cache phase 1).
            "warm_cache_credit": 0.0,
        }))
    out.sort(key=lambda x: (-x[2], x[1].kind_fields.get("provider", "")))
    return out


SPEC = KindSpec(
    id=KIND, record_types=("trained_model", "execution_target"), policy="ranked", schema_version=1,
    schemas={"trained_model": TRAINED_MODEL_SCHEMA, "execution_target": EXECUTION_TARGET_SCHEMA},
    roles=(Role("endpoint", signed=False, required=True),), adapter="axiom.llm.gateway:Gateway",
    derived=("measured", "quarantined", "local_only_eligible"), uri_schemes=("http:", "axiom-gateway:"),
    title="A language model and the endpoints that serve it", guard=_guard, rank=_rank, admits=_admits,
)
register_kind(SPEC, core=True)


# -- the read adapter -----------------------------------------------------------------------------

#: The gateway's own field mapping (``Gateway._load_config``), kept equal by a parity test.
def provider_from_entry(p: Mapping[str, Any]) -> Any:
    from axiom.llm.gateway import LLMProvider

    return LLMProvider(
        name=p.get("name", ""), uid=p.get("uid", ""), endpoint=p.get("endpoint", ""), model=p.get("model", ""),
        api_key_env=p.get("api_key_env", ""), priority=p.get("priority", 99), use_for=p.get("use_for", ["fallback"]),
        routing_tier=p.get("routing_tier", "any"), routing_tags=p.get("routing_tags", []),
        requires_vpn=p.get("requires_vpn", False), verify_ssl=p.get("verify_ssl", True),
        tool_mode=p.get("tool_mode", "auto"), max_tokens_default=p.get("max_tokens_default", 0),
        transport=p.get("transport", "direct"), placement=p.get("placement", ""), node_host=p.get("node_host", ""),
        cost_per_1k_input=p.get("cost_per_1k_input"), cost_per_1k_output=p.get("cost_per_1k_output"),
        cache_read_price=p.get("cache_read_price"), cache_write_price=p.get("cache_write_price"),
        cache_mode=p.get("cache_mode"), affinity_field=str(p.get("affinity_field", "") or ""),
        cache_min_tokens=int(p.get("cache_min_tokens", 0) or 0), context_window=int(p.get("context_window", 0) or 0),
        token_limit_param=p.get("token_limit_param", ""), request_timeout_s=float(p.get("request_timeout_s", 0) or 0),
        reasoning_effort=str(p.get("reasoning_effort", "") or ""), reasoning_param=str(p.get("reasoning_param", "") or ""),
    )


def read_entries(path: Path) -> list[dict[str, Any]]:
    """The provider entries the gateway would load, in its order: named, unique by name and by uid."""
    from axiom.infra.toml_compat import tomllib

    with open(path, "rb") as f:
        config = tomllib.load(f)
    providers = (config.get("gateway") or {}).get("providers") or []
    seen_names: set[str] = set()
    seen_uids: set[str] = set()
    out = []
    for p in providers:
        if not isinstance(p, dict) or not p.get("name") or p["name"] in seen_names:
            continue
        uid = p.get("uid", "")
        if uid and uid in seen_uids:
            continue
        seen_names.add(p["name"])
        if uid:
            seen_uids.add(uid)
        out.append(p)
    return sorted(out, key=lambda p: p.get("priority", 99))


def cache_profile(provider: Any, raw: Mapping[str, Any]) -> dict[str, Any]:
    """ADR-272 D1 from the entry's declarations, then what the gateway already knows by model and host."""
    from axiom.llm import affinity, cache_markers

    facts = cache_markers.facts_of(provider)
    mode = {"explicit": "marked", "marked": "marked", "automatic": "automatic"}.get(facts.mode if facts else "", "none")
    field = affinity.field_for(provider)
    prof: dict[str, Any] = {
        "mode": mode, "markers": "content-block" if mode == "marked" else None,
        "min_prefix_tokens": int(facts.min_tokens) if facts else 0,
        "lifetimes": {str(k): float(v) for k, v in (provider.cache_write_price or {}).items()},
        "read_price": provider.cache_read_price,
        "affinity": {"where": "body", "field": field} if field else {"where": "none", "field": None},
        "reports": str(raw.get("cache_reports") or ("usage" if mode != "none" else "none")),
        "scope": raw.get("cache_scope"), "retention": raw.get("cache_retention"),
    }
    return prof


def entry_kind(provider: Any, raw: Mapping[str, Any]) -> str:
    declared = raw.get("entry_kind")
    if declared in ENTRY_KINDS:
        return str(declared)
    from axiom.llm.placement import placement_of

    pl = placement_of(provider)
    if pl.placement == "local":
        return "local"
    if pl.placement == "remote-node":
        return "site" if pl.verified else "hosted"
    return "hosted_router" if "openrouter.ai" in (pl.host or "") else "hosted"


def reach_of(provider: Any) -> dict[str, Any]:
    """Where the endpoint resolves, from its address (the gateway's placement rules); unresolvable is outside.

    Read from an address, not checked, so its state is ``unverified`` and the lookup treats it as
    ``outside`` until the reach resolver (spec 7.1) writes a verified check with a receipt.

    A ``site`` endpoint is inside the controlled zone when the site's configuration clears it for
    controlled content (tier ``export_controlled``), which is the declaration local-only mode reads today.
    """
    from axiom.llm.placement import placement_of

    pl = placement_of(provider)
    cls = {"local": "node", "remote-node": "site" if pl.verified else "outside"}.get(pl.placement, "outside")
    return {"class": cls, "state": "unverified", "controlled_zone": provider.routing_tier == "export_controlled",
            "checked_at": None, "receipt": None, "method": "address"}


def _h(value: Any) -> str:
    from .records import canonical_json

    return hashlib.sha256(canonical_json(value).encode()).hexdigest()[:12]


def records_for(raw: Mapping[str, Any], *, kinds: KindRegistry, file_sha256: str, at: datetime) -> list[Entry]:
    """One provider entry as its trained-model and execution-target records, both ``staged``."""
    p = provider_from_entry(raw)
    tm_fields: dict[str, Any] = {"core": {"output_class": "predicted"}, "model": p.model or p.name,
                                 "tool_use": p.tool_mode if p.tool_mode in ("auto", "native", "shim") else "auto"}
    if p.context_window:
        tm_fields["context_window"] = int(p.context_window)
    if p.reasoning_effort:
        tm_fields["reasoning_effort"] = p.reasoning_effort
    tm_name = f"llm/{refs.slug(p.model or p.name)}"
    tm = build_revision({
        "ref": refs.format_ref(tm_name, _h(tm_fields)), "record_type": "trained_model", "kind": KIND,
        "title": p.model or p.name, "owner": "@operator:site", "kind_fields": tm_fields,
    }, kinds=kinds, created_by=SOURCE, now=at, source=SOURCE)
    endpoint = p.endpoint if str(p.endpoint).startswith(("http:", "https:")) else f"axiom-gateway:{refs.slug(p.name)}"
    pl_core = {"local": "local", "site": "site", "peer": "peer"}.get(entry_kind(p, raw), "hosted")
    t_fields: dict[str, Any] = {
        "core": {"executor": "remote" if pl_core == "hosted" else "host", "placement": pl_core,
                 "dependencies": [{"what": "endpoint", "address": endpoint}]},
        "serves": tm.ref, "provider": p.name, "provider_uid": p.uid, "entry_kind": entry_kind(p, raw),
        "tier": p.routing_tier if p.routing_tier in TIERS else "any", "routing_tags": list(p.routing_tags),
        "priority": int(p.priority), "use_for": list(p.use_for), "transport": p.transport,
        "requires_vpn": bool(p.requires_vpn), "cache_profile": cache_profile(p, raw),
    }
    if p.cost_per_1k_input is not None and p.cost_per_1k_output is not None:
        t_fields["price"] = {"input_per_1k_usd": float(p.cost_per_1k_input),
                             "output_per_1k_usd": float(p.cost_per_1k_output)}
    if isinstance(raw.get("attested"), Mapping):
        t_fields["attested"] = dict(raw["attested"])
    reach = reach_of(p)
    t_name = f"llm-endpoint/{refs.slug(p.name)}"
    target = build_revision({
        "ref": refs.format_ref(t_name, _h(t_fields)), "record_type": "execution_target",
        "kind": KIND, "title": p.name, "owner": "@operator:site", "kind_fields": t_fields,
        "artifacts": [{"role": "endpoint", "uri": endpoint}],
    }, kinds=kinds, created_by=SOURCE, now=at, source=SOURCE)
    target = with_derived(target, reach=reach, local_only_eligible=Mode(local_only=True).admits(reach, at),
                          measured={}, quarantined=False)
    evidence = (f"llm-providers.toml sha256:{file_sha256}",)

    def staged(rev: Revision) -> Entry:
        return Entry(rev, (lifecycle.Transition(rev.ref, None, "staged", SOURCE, at, evidence=evidence),))

    return [staged(tm), staged(target)]


def providers_path(config_dir: Path | None = None) -> Path | None:
    from axiom.llm.gateway import PROVIDERS_FILENAME, default_providers_dir

    d = Path(config_dir) if config_dir else default_providers_dir()
    for name in (PROVIDERS_FILENAME, "models.toml"):
        if (d / name).exists():
            return d / name
    return None


def source(options: Mapping[str, Any]) -> MemorySource:
    """The ``legacy:llm-config`` source. Reads the file; never writes it."""
    kinds: KindRegistry = options["kinds"]
    path = options.get("llm_providers_path") or providers_path(options.get("llm_config_dir"))
    if path is None:
        return MemorySource(SOURCE, [])
    data = Path(path).read_bytes()
    at = datetime.fromtimestamp(Path(path).stat().st_mtime, UTC)
    digest = hashlib.sha256(data).hexdigest()
    entries: list[Entry] = []
    by_ref: dict[str, Entry] = {}
    for raw in read_entries(Path(path)):
        try:
            for e in records_for(raw, kinds=kinds, file_sha256=digest, at=at):
                by_ref.setdefault(e.revision.ref, e)
        except Exception as exc:  # noqa: BLE001 - one entry that does not read is reported, not fatal
            log.warning("corral: provider %r in %s does not read as a record: %s", raw.get("name"), path, exc)
    entries = [by_ref[k] for k in sorted(by_ref)]
    return MemorySource(SOURCE, entries)


register_source(SOURCE, source)

__all__ = ["CACHE_PROFILE_SCHEMA", "ENTRY_KINDS", "KIND", "SOURCE", "SPEC", "cache_profile", "entry_kind",
           "provider_from_entry", "providers_path", "reach_of", "read_entries", "records_for", "source"]
