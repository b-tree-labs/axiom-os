# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Phase B2 of spec-model-corral section 12: the lookup contract and its receipts.

The ranked policy's generic half (filters, guard, ranking, fallbacks, receipt) is here with a
test kind. The strict policy's interface and refusal shape are here; its implementation for a
trained-model kind is a later slice, so a strict kind with no policy refuses ``no_profile``.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from axiom.extensions.builtins.corral import kinds, lifecycle, lookup, receipts, sources

from ._world import NOW, build, draft, registry_with


def _ranked_kind(**over):
    base = dict(
        id="test:endpoint", record_types=("trained_model", "execution_target"), policy="ranked",
        schemas={"trained_model": {"type": "object", "properties": {"tools": {"type": "boolean"}}},
                 "execution_target": {"type": "object", "properties": {
                     "serves": {"type": "string"}, "priority": {"type": "integer"},
                     "group": {"type": "string"}}}},
        schema_version=1, derived=(), uri_schemes=("http:",),
        guard=lambda tm, target, request, mode: (
            "capability_need" if "tools" in request.need.capabilities and not tm.kind_fields.get("tools") else None),
        rank=lambda pairs, request: [
            (tm, t, float(-t.kind_fields.get("priority", 99)), {"priority": t.kind_fields.get("priority", 99)})
            for tm, t in pairs],
    )
    base.update(over)
    return kinds.KindSpec(**base)


def _staged(rev):
    return sources.Entry(rev, (lifecycle.Transition(rev.ref, None, "staged", "@ana:site", NOW, approval="att"),))


def _pair(reg, name, *, priority, tools=True, reach="outside", zone=False, labels=("public",), state="staged",
          group="hosted"):
    tm = build(draft("trained_model", name=name, kind="test:endpoint",
                     kind_fields={"core": {"output_class": "predicted"}, "tools": tools}), reg)
    target = build(draft("execution_target", name=f"{name}-target", kind="test:endpoint", labels=list(labels),
                         kind_fields={"core": {"executor": "remote", "placement": "hosted"}, "serves": tm.ref,
                                      "priority": priority, "group": group}), reg)
    target = sources.with_derived(target, reach={"class": reach, "controlled_zone": zone, "state": "verified",
                                                 "checked_at": NOW.isoformat(), "receipt": "crl_reach"})
    entry = _staged if state == "staged" else (lambda r: sources.Entry(r, (lifecycle.registered(r.ref, by="@a:s", now=NOW),)))
    return [entry(tm), entry(target)]


@pytest.fixture
def world(tmp_path):
    reg = registry_with(_ranked_kind())
    src = sources.MemorySource("test", [
        *_pair(reg, "alpha", priority=1),
        *_pair(reg, "beta", priority=2, tools=False),
        *_pair(reg, "gamma", priority=3, reach="node"),
        *_pair(reg, "delta", priority=4, state="candidate"),
        *_pair(reg, "eps", priority=5, labels=("public", "export_controlled"), reach="site", zone=True),
    ])
    sink = receipts.JsonlSink(tmp_path / "receipts")
    return reg, sources.Catalog([src], reg), sink


def _ranked(**over):
    base = dict(kind="test:endpoint", need=lookup.Need(model_class="smart", capabilities=("tools",)),
                labels=("public",))
    base.update(over)
    return lookup.RankedRequest(**base)


def _read(sink):
    return [json.loads(line) for f in sorted(sink.root.glob("*.jsonl")) for line in f.read_text().splitlines()]


def test_cr_k1_every_removed_record_carries_a_code_from_the_closed_set(world):
    """CR-K1"""
    reg, cat, sink = world
    out = lookup.lookup(_ranked(), catalog=cat, sink=sink, now=NOW)
    removed = {r["ref"]: r["reason"] for r in out.removed}
    assert removed["corral:beta@1"] == "capability_need"
    assert removed["corral:delta@1"] == "not_servable"
    assert all(code in lookup.RANKED_REMOVALS for code in removed.values())


def test_cr_k2_no_ranking_or_fallback_contains_a_removed_record(world):
    """CR-K2"""
    reg, cat, sink = world
    out = lookup.lookup(_ranked(), catalog=cat, sink=sink, now=NOW)
    gone = {r["ref"] for r in out.removed}
    shown = {x["trained_model"] for x in out.ranking} | {x["trained_model"] for x in out.fallbacks}
    assert shown and not shown & gone
    assert [x["trained_model"] for x in out.ranking] == ["corral:alpha@1", "corral:gamma@1", "corral:eps@1"]
    assert out.survivors[0] == {"trained_model": "corral:alpha@1", "target": "corral:alpha-target@1"}


def test_cr_k3_a_fallback_outside_its_homogeneous_group_goes_back_through_the_guard(world):
    """CR-K3: the first choice's group is ``public/hosted``; a fallback from another group is re-guarded."""
    reg, cat, sink = world
    calls = []

    def guard(tm, target, request, mode):
        calls.append(target.ref)
        return None

    cat.kinds.register(_ranked_kind(schema_version=2, guard=guard, title="v2"))
    out = lookup.lookup(_ranked(labels=("public",)), catalog=cat, sink=sink, now=NOW)
    assert out.fallbacks
    first = out.ranking[0]["target"]
    regarded = [f for f in out.fallbacks if f.get("regarded")]
    assert regarded and all(calls.count(f["target"]) == 2 for f in regarded)
    assert first not in [f["target"] for f in out.fallbacks]


def test_cr_k5_a_strict_kind_asked_with_ranked_fields_and_the_reverse_refuse_policy_mismatch(world, tmp_path):
    """CR-K5"""
    reg, cat, sink = world
    reg.register(kinds.KindSpec(id="test:keyed", record_types=("trained_model",), schemas={}, schema_version=1,
                                policy="strict"))
    out = lookup.lookup(_ranked(kind="test:keyed"), catalog=cat, sink=sink, now=NOW)
    assert out.refusal == "policy_mismatch" and not out.ranking
    strict = lookup.StrictRequest(kind="test:endpoint", body={"configuration": {"ref": "cfg-1", "values": {}},
                                  "quantities": ("q",), "rung": "shadow"})
    res = lookup.lookup(strict, catalog=cat, sink=sink, now=NOW)
    assert res.decision == "refuse" and res.reason == "policy_mismatch"


def test_cr_s13_a_strict_kind_with_no_credibility_profile_refuses_no_profile(world):
    """CR-S13"""
    reg, cat, sink = world
    reg.register(kinds.KindSpec(id="test:keyed", record_types=("trained_model",), schemas={}, schema_version=1,
                                policy="strict"))
    res = lookup.lookup(lookup.StrictRequest(kind="test:keyed", body={"configuration": {"ref": "cfg-1", "values": {}},
                                             "quantities": ("q",), "rung": "model"}), catalog=cat, sink=sink, now=NOW)
    assert res.decision == "refuse" and res.reason == "no_profile"
    assert res.revision is None and res.fallback is None
    assert set(res.to_dict()) == {"decision", "revision", "target", "p_r", "warm", "reason", "fallback", "scores",
                                  "stamp", "warnings", "confirmation", "receipt"}


def test_the_strict_refusal_reasons_are_the_spec_set():
    assert {"stale_configuration", "no_qualified_revision", "configuration_uncertain", "no_profile",
            "copy_unverified", "reach_exceeds_mode", "policy_mismatch"} <= lookup.STRICT_REASONS


def test_cr_x4_local_only_removes_targets_reaching_outside_before_ranking(world):
    """CR-X4 (the filter's half; measured reach is phase B3)."""
    reg, cat, sink = world
    out = lookup.lookup(_ranked(), catalog=cat, sink=sink, now=NOW, mode=lookup.Mode(local_only=True))
    assert [x["trained_model"] for x in out.ranking] == ["corral:gamma@1", "corral:eps@1"]
    assert {r["ref"]: r["reason"] for r in out.removed}["corral:alpha-target@1"] == "reach_exceeds_mode"


def test_cr_x5_air_gapped_admits_only_node_and_enclosure(world):
    """CR-X5"""
    reg, cat, sink = world
    out = lookup.lookup(_ranked(), catalog=cat, sink=sink, now=NOW, mode=lookup.Mode(air_gapped=True))
    assert [x["trained_model"] for x in out.ranking] == ["corral:gamma@1"]


def test_labels_are_checked_against_the_target(world):
    reg, cat, sink = world
    out = lookup.lookup(_ranked(labels=("export_controlled",)), catalog=cat, sink=sink, now=NOW)
    assert [x["trained_model"] for x in out.ranking] == ["corral:eps@1"]
    assert {r["ref"]: r["reason"] for r in out.removed}["corral:alpha-target@1"] == "label_not_admitted"


def test_an_unverified_source_is_not_read(world, tmp_path):
    reg, cat, sink = world
    bad = sources.MemorySource("copy", list(cat.sources[0].entries()), verified=False)
    out = lookup.lookup(_ranked(), catalog=sources.Catalog([bad], reg), sink=sink, now=NOW)
    assert not out.ranking and all(r["reason"] == "copy_unverified" for r in out.removed)


def test_cr_c1_every_lookup_writes_one_receipt_with_the_section_6_fields(world):
    """CR-C1"""
    reg, cat, sink = world
    reg.register(kinds.KindSpec(id="test:keyed", record_types=("trained_model",), schemas={}, schema_version=1,
                                policy="strict"))
    a = lookup.lookup(_ranked(), catalog=cat, sink=sink, now=NOW)
    b = lookup.lookup(_ranked(kind="test:keyed"), catalog=cat, sink=sink, now=NOW)
    c = lookup.lookup(lookup.StrictRequest(kind="test:keyed", body={"configuration": {"ref": "c", "values": {}},
                                           "quantities": (), "rung": "model"}), catalog=cat, sink=sink, now=NOW)
    got = _read(sink)
    assert [r["receipt"] for r in got] == [a.receipt, b.receipt, c.receipt]
    for r in got:
        assert r["decision_type"] == "corral.lookup"
        assert {"policy", "request", "copy", "candidates", "removed", "scores", "decision", "mode",
                "latency_ms"} <= set(r)


def test_cr_c3_no_receipt_contains_prompt_text(world):
    """CR-C3"""
    reg, cat, sink = world
    req = _ranked(conversation_key="conv-1")
    out = lookup.lookup(req, catalog=cat, sink=sink, now=NOW, extra_request={"prompt": "MARKER-XYZZY secret"})
    assert out.receipt
    assert "MARKER-XYZZY" not in "".join(f.read_text() for f in sink.root.glob("*.jsonl"))


def test_a_ranked_lookup_on_an_unconfirmed_copy_answers_and_warns(world):
    """Decision 2026-12-01 #1 (copy age warns, never refuses), on the ranked policy."""
    reg, cat, sink = world
    entries = list(cat.sources[0].entries())
    stale = sources.Confirmation(last_confirmed_at=NOW - timedelta(days=30), expected_cadence_s=86400.0)
    copy = sources.MemorySource("copy", entries, confirmation=stale)
    out = lookup.lookup(_ranked(), catalog=sources.Catalog([copy], reg), sink=sink, now=NOW)
    assert out.ranking
    assert out.confirmation["warning"] is True
    assert any(w.startswith("registry_unconfirmed") for w in out.warnings)
    assert _read(sink)[-1]["decision"]["warnings"] == out.warnings


def test_an_unknown_kind_is_refused(world):
    reg, cat, sink = world
    out = lookup.lookup(_ranked(kind="test:nobody"), catalog=cat, sink=sink, now=NOW)
    assert out.refusal == "unknown_kind"


def test_copy_age_never_refuses_a_strict_control_path_lookup(world):
    """Decision 2026-12-01 #1 (#2589): an unconfirmed copy warns on the control path too; the policy still decides."""
    reg, cat, sink = world
    called = []

    def policy(req, candidates, now):
        called.append([e.revision.ref for e in candidates])
        return lookup.StrictResult(decision="select", revision=candidates[0].revision.ref, p_r=0.99)

    reg.register(kinds.KindSpec(id="test:keyed", record_types=("trained_model",), schemas={}, schema_version=1,
                                policy="strict", strict=policy))
    rev = build(draft("trained_model", name="keyed", kind="test:keyed"), reg)
    entry = sources.Entry(rev, (lifecycle.Transition(rev.ref, None, "staged", "@ana:site", NOW, approval="att"),))
    old = sources.Confirmation(last_confirmed_at=NOW - timedelta(days=400), expected_cadence_s=3600.0)
    copy = sources.MemorySource("copy", [entry], confirmation=old)
    res = lookup.lookup(lookup.StrictRequest(kind="test:keyed", body={"configuration": {"ref": "c", "values": {}},
                                             "rung": "twin", "control_path": True}),
                        catalog=sources.Catalog([copy], reg), sink=sink, now=NOW)
    assert called == [[rev.ref]]
    assert res.decision == "select" and res.reason is None
    assert res.confirmation["warning"] is True
    assert any(w.startswith("registry_unconfirmed") for w in res.warnings)
    assert not any("copy" in r for r in lookup.STRICT_REASONS - {"copy_unverified"})


@pytest.mark.parametrize("reach", [
    {"class": "node"},                                                                    # no state
    {"class": "node", "state": "verified", "checked_at": NOW.isoformat()},                # no receipt
    {"class": "node", "state": "unverified", "checked_at": NOW.isoformat(), "receipt": "r"},
    {"class": "node", "state": "verified", "receipt": "r",
     "checked_at": (NOW - timedelta(hours=2)).isoformat()},                               # stale
])
def test_a_reach_not_verified_and_fresh_reads_as_outside(reach):
    """Reach is checked, not trusted (spec 7.1): anything not verified is the widest class."""
    assert lookup.reach_class(reach, NOW, 1800) == "outside"
    assert not lookup.Mode(local_only=True).admits(reach, NOW)
    assert lookup.reach_state(reach, NOW, 1800) in ("unverified", "stale")


def test_a_verified_fresh_reach_is_its_class():
    reach = {"class": "node", "state": "verified", "receipt": "r", "checked_at": NOW.isoformat()}
    assert lookup.reach_state(reach, NOW, 1800) == "verified" and lookup.reach_class(reach, NOW, 1800) == "node"


def _placement_kind():
    return kinds.KindSpec(
        id="test:target", record_types=("execution_target",), schemas={}, schema_version=1, policy="strict",
        strict_request_schema={"type": "object", "required": ["needs"],
                               "properties": {"needs": {"type": "object", "required": ["kind"]}}})


def test_a_strict_body_is_checked_against_the_kinds_request_schema(world):
    reg, cat, sink = world
    reg.register(_placement_kind())
    res = lookup.lookup(lookup.StrictRequest(kind="test:target", body={"needs": {}}), catalog=cat, sink=sink, now=NOW)
    assert res.decision == "refuse" and res.reason == "request_invalid"
    assert res.warnings[0].startswith("body.needs")


def test_a_strict_policy_attaches_from_outside_the_core_and_sees_targets_the_mode_admits(world, monkeypatch):
    """ADR-297 D4: placement is one strict lookup; the owning extension registers its policy."""
    reg, cat, sink = world
    monkeypatch.setattr(sources, "_KINDS", [*sources._KINDS, (_placement_kind(), False)])
    monkeypatch.setattr(sources, "_POLICIES", {})
    seen = []

    def match(req, candidates, now):
        seen.append(sorted(e.revision.ref for e in candidates))
        return lookup.StrictResult(decision="select", target=candidates[0].revision.ref)

    sources.register_policy("test:target", strict=match)
    reg2 = sources.default_kinds()
    assert reg2.get("test:target").strict is match
    near = build(draft("execution_target", name="near", kind="test:target"), reg2)
    far = build(draft("execution_target", name="far", kind="test:target"), reg2)
    near = sources.with_derived(near, reach={"class": "node", "state": "verified", "receipt": "r",
                                             "checked_at": NOW.isoformat()})
    cat2 = sources.Catalog([sources.MemorySource("t", [_staged(near), _staged(far)])], reg2)
    res = lookup.lookup(lookup.StrictRequest(kind="test:target", body={"needs": {"kind": "build.job"}}),
                        catalog=cat2, sink=sink, now=NOW, mode=lookup.Mode(local_only=True))
    assert seen == [["corral:near@1"]] and res.decision == "select" and res.target == "corral:near@1"


def test_a_strict_policy_never_attaches_to_a_ranked_kind(world):
    reg, cat, sink = world
    with pytest.raises(kinds.KindError):
        reg.attach("test:endpoint", strict=lambda *a: None)
    with pytest.raises(kinds.KindError):
        reg.attach("test:nobody", strict=lambda *a: None)
