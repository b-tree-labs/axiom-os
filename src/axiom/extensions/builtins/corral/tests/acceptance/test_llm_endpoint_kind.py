# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The LLM endpoint kind and its read adapter over the providers file (spec 3.2 and 10.1, row CR-M1).

The gateway keeps reading the providers file itself; these tests prove Corral reads the same
entries, changes nothing on disk, and carries what the cache markers and the affinity key need.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.corral import llm_endpoint, lookup, receipts, sources

PROVIDERS = """
[gateway]
default_routing = "auto"

[[gateway.providers]]
name = "local-qwen"
endpoint = "http://localhost:11434/v1"
model = "qwen3:32b"
priority = 1
routing_tier = "export_controlled"
context_window = 32768
cache_mode = "automatic"

[[gateway.providers]]
name = "site-gpu"
endpoint = "http://10.20.0.5:8000/v1"
model = "llama-4-70b"
priority = 2
routing_tier = "private"
requires_vpn = true

[[gateway.providers]]
name = "claude-sonnet"
endpoint = "https://api.anthropic.com/v1"
model = "claude-sonnet-5"
priority = 3
routing_tier = "public"
cost_per_1k_input = 0.003
cost_per_1k_output = 0.015
cache_read_price = 0.1
cache_write_price = { "5m" = 1.25, "1h" = 2.0 }

[[gateway.providers]]
name = "gateway-route"
endpoint = "https://api.portkey.ai/v1"
model = "gpt-5.6-terra"
priority = 4
routing_tier = "public"
affinity_field = "prompt_cache_key"
entry_kind = "hosted_gateway_under_agreement"
attested = { regimes = ["public"], retention = "zdr", training_use = false }

[[gateway.providers]]
name = "router"
endpoint = "https://openrouter.ai/api/v1"
model = "openai/gpt-5.5"
priority = 5
routing_tier = "public"

[[gateway.providers]]
name = "router"
endpoint = "https://duplicate.example.com/v1"
model = "dup"
"""

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


@pytest.fixture
def config(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    path = d / "llm-providers.toml"
    path.write_text(PROVIDERS)
    return path


@pytest.fixture
def catalog(config):
    reg = sources.default_kinds()
    src = llm_endpoint.source({"kinds": reg, "llm_providers_path": config})
    return sources.Catalog([src], reg)


def _target(cat, provider):
    return next(e.revision for e, _ in cat.find(kind=llm_endpoint.KIND, record_type="execution_target")
                if e.revision.kind_fields["provider"] == provider)


def test_cr_m1_provider_configuration_reads_as_llm_endpoint_records_and_nothing_changes_on_disk(config):
    """CR-M1"""
    before = (config.read_bytes(), config.stat().st_mtime_ns, sorted(p.name for p in config.parent.iterdir()))
    reg = sources.default_kinds()
    src = llm_endpoint.source({"kinds": reg, "llm_providers_path": config})
    cat = sources.Catalog([src], reg)
    after = (config.read_bytes(), config.stat().st_mtime_ns, sorted(p.name for p in config.parent.iterdir()))
    assert before == after
    targets = cat.find(kind=llm_endpoint.KIND, record_type="execution_target")
    models = cat.find(kind=llm_endpoint.KIND, record_type="trained_model")
    assert [e.revision.kind_fields["provider"] for e, _ in targets] == sorted(
        ["local-qwen", "site-gpu", "claude-sonnet", "gateway-route", "router"],
        key=lambda n: [e.revision.ref for e, _ in targets if e.revision.kind_fields["provider"] == n][0])
    assert len(targets) == 5 and len(models) == 5  # the duplicate name is skipped, as the gateway skips it
    digest = hashlib.sha256(config.read_bytes()).hexdigest()
    for e, s in targets + models:
        assert e.state() == "staged" and e.revision.source == "legacy:llm-config"
        assert e.transitions[0].evidence == (f"llm-providers.toml sha256:{digest}",)
        assert s.name == "legacy:llm-config"
        assert cat.get(e.revision.kind_fields.get("serves", e.revision.ref)) is not None


def test_the_adapter_reads_the_same_providers_the_gateway_loads(config, monkeypatch):
    """Parity: the field mapping equals ``Gateway._load_config``'s, entry by entry."""
    from axiom.llm.gateway import Gateway

    monkeypatch.setattr(Gateway, "_discover_local_llm", lambda self: None)
    gw = Gateway(config.parent)
    mine = [llm_endpoint.provider_from_entry(p) for p in llm_endpoint.read_entries(config)]
    assert [p.name for p in mine] == [p.name for p in gw.providers]
    for a, b in zip(mine, gw.providers, strict=True):
        fields = [f.name for f in dataclasses.fields(a) if f.name != "instance_id"]
        assert {f: getattr(a, f) for f in fields} == {f: getattr(b, f) for f in fields}
        assert a.config_hash == b.config_hash


def test_a_route_through_a_gateway_under_agreement_is_one_endpoint_record(catalog):
    """A hosted route: a gateway under agreement, model gpt-5.6-terra, tier public, not local-only."""
    t = _target(catalog, "gateway-route")
    assert t.kind_fields["tier"] == "public"
    assert t.kind_fields["entry_kind"] == "hosted_gateway_under_agreement"
    assert t.derived["local_only_eligible"] is False and t.derived["reach"]["class"] == "outside"
    assert t.kind_fields["attested"] == {"regimes": ["public"], "retention": "zdr", "training_use": False}
    tm = catalog.get(t.kind_fields["serves"])[0].revision
    assert tm.kind_fields["model"] == "gpt-5.6-terra" and tm.ref.startswith("corral:llm/gpt-5-6-terra@")
    (pointer,) = t.artifacts
    assert pointer.role == "endpoint" and pointer.uri == "https://api.portkey.ai/v1" and pointer.sha256 is None


def test_the_cache_profile_carries_what_markers_and_affinity_need(catalog):
    """ADR-272 D1: mode, markers, minimum prefix, lifetimes, read price, affinity; known by model and host."""
    claude = _target(catalog, "claude-sonnet").kind_fields["cache_profile"]
    assert claude["mode"] == "marked" and claude["markers"] == "content-block"
    assert claude["min_prefix_tokens"] == 1024
    assert claude["lifetimes"] == {"5m": 1.25, "1h": 2.0} and claude["read_price"] == 0.1
    assert claude["affinity"] == {"where": "none", "field": None}
    portkey = _target(catalog, "gateway-route").kind_fields["cache_profile"]
    assert portkey["affinity"] == {"where": "body", "field": "prompt_cache_key"}
    assert _target(catalog, "router").kind_fields["cache_profile"]["affinity"]["field"] == "session_id"
    local = _target(catalog, "local-qwen").kind_fields["cache_profile"]
    assert local["mode"] == "automatic" and local["markers"] is None
    site = _target(catalog, "site-gpu").kind_fields["cache_profile"]
    assert site["mode"] == "none" and site["reports"] == "none"  # no profile: mode none, reports none


def test_tier_entry_kind_and_local_only_eligibility(catalog):
    by = {p: _target(catalog, p) for p in ("local-qwen", "site-gpu", "claude-sonnet", "router")}
    assert by["local-qwen"].kind_fields["entry_kind"] == "local"
    assert by["local-qwen"].derived["reach"] == {"class": "node", "state": "unverified", "controlled_zone": True,
                                                 "checked_at": None, "receipt": None, "method": "address"}
    # Read from the address, not checked: not eligible until the reach resolver verifies it (spec 7.1).
    assert by["local-qwen"].derived["local_only_eligible"] is False
    assert by["site-gpu"].kind_fields["entry_kind"] == "site"
    assert by["site-gpu"].derived["reach"]["class"] == "site"
    assert by["site-gpu"].derived["local_only_eligible"] is False  # private, not cleared: outside the controlled zone
    assert by["claude-sonnet"].kind_fields["price"] == {"input_per_1k_usd": 0.003, "output_per_1k_usd": 0.015}
    assert "price" not in by["site-gpu"].kind_fields  # absent means unpriced, never free
    assert by["router"].kind_fields["entry_kind"] == "hosted_router"


def _lookup(cat, tmp_path, **over):
    req = dict(kind=llm_endpoint.KIND, need=lookup.Need(model_class="smart", context_tokens=1000, output_tokens=500),
               labels=("public",))
    mode = over.pop("mode", None)
    req.update(over)
    return lookup.lookup(lookup.RankedRequest(**req), catalog=cat, sink=receipts.JsonlSink(tmp_path / "r"),
                         mode=mode, now=NOW)


def test_the_ranked_lookup_orders_endpoints_as_the_gateway_does(catalog, tmp_path):
    out = _lookup(catalog, tmp_path)
    providers = [catalog.get(r["target"])[0].revision.kind_fields["provider"] for r in out.ranking]
    assert providers == ["local-qwen", "site-gpu", "claude-sonnet", "gateway-route", "router"]
    assert out.ranking[0]["features"]["warm_cache_credit"] == 0.0


def test_controlled_content_reaches_only_endpoints_cleared_for_it(catalog, tmp_path):
    out = _lookup(catalog, tmp_path, labels=("export_controlled",))
    assert [catalog.get(r["target"])[0].revision.kind_fields["provider"] for r in out.ranking] == ["local-qwen"]


def test_local_only_admits_no_endpoint_whose_reach_is_unverified(catalog, tmp_path):
    """An address-derived reach reads as outside: local-only admits nothing until a check verifies it."""
    out = _lookup(catalog, tmp_path, mode=lookup.Mode(local_only=True))
    assert out.ranking == []
    assert len(out.removed) == 5 and all(r["reason"] == "reach_exceeds_mode" for r in out.removed)


def test_local_only_admits_a_verified_local_endpoint(catalog, tmp_path):
    entries = []
    for e, _ in catalog.entries():
        r = e.revision
        if r.record_type == "execution_target" and r.kind_fields["provider"] == "local-qwen":
            r = sources.with_derived(r, reach={**r.derived["reach"], "state": "verified", "receipt": "crl_x",
                                               "checked_at": NOW.isoformat()})
        entries.append(sources.Entry(r, e.transitions))
    cat = sources.Catalog([sources.MemorySource("t", entries)], catalog.kinds)
    out = _lookup(cat, tmp_path, mode=lookup.Mode(local_only=True))
    assert [cat.get(r["target"])[0].revision.kind_fields["provider"] for r in out.ranking] == ["local-qwen"]


def test_the_guard_removes_with_adr_234_codes(catalog, tmp_path):
    out = _lookup(catalog, tmp_path, need=lookup.Need(context_tokens=40000), budget_usd=10.0,
                  labels=("internal",))
    reasons = {catalog.get(r["ref"])[0].revision.kind_fields.get("model"): r["reason"] for r in out.removed
               if catalog.get(r["ref"])[0].revision.record_type == "trained_model"}
    assert reasons["qwen3:32b"] == "capability_need"  # 40k tokens over a 32k window
    assert reasons["llama-4-70b"] == "budget"  # unpriced, under a budget
    assert reasons["openai/gpt-5.5"] == "hosted_router"  # a non-public label never goes to a router
    survivors = [catalog.get(r["target"])[0].revision.kind_fields["provider"] for r in out.ranking]
    assert survivors == ["claude-sonnet"]  # the portkey route is unpriced too


def test_no_secret_is_read_into_a_record(config, catalog):
    config.write_text(PROVIDERS.replace('model = "llama-4-70b"', 'model = "llama-4-70b"\napi_key_env = "SITE_KEY"'))
    reg = sources.default_kinds()
    cat = sources.Catalog([llm_endpoint.source({"kinds": reg, "llm_providers_path": config})], reg)
    dumped = json.dumps([e.revision.to_dict() for e, _ in cat.entries()])
    assert "SITE_KEY" not in dumped and "api_key" not in dumped


def test_a_missing_providers_file_is_an_empty_source(tmp_path):
    src = llm_endpoint.source({"kinds": sources.default_kinds(), "llm_config_dir": tmp_path})
    assert list(src.entries()) == []


def test_the_default_catalog_includes_the_adapter():
    assert llm_endpoint.KIND in {k.id for k in sources.default_kinds().all()}
    assert "legacy:llm-config" in sources._FACTORIES
