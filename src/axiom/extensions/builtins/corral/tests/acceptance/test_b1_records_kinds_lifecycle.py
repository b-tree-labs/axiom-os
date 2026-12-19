# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Phase B1 of spec-model-corral section 12: records, kinds, pointers and lifecycle.

Each test names the acceptance row it carries (CR-R*, CR-P*, CR-L*).
"""

from __future__ import annotations

import hashlib

import pytest

from axiom.extensions.builtins.corral import kinds, lifecycle, records, refs
from axiom.extensions.builtins.corral.records import Refused

from ._world import HASH, NOW, build, draft, registry_with, widget_kind

# -- records and kinds -----------------------------------------------------------------------


@pytest.mark.parametrize("record_type", records.RECORD_TYPES)
def test_cr_r1_each_record_type_registers_with_core_fields_and_a_core_kind(record_type):
    """CR-R1"""
    rev = build(draft(record_type, name=f"demo-{record_type.replace('_', '-')}"))
    assert rev.record_type == record_type
    assert rev.kind == kinds.CORE_KIND
    assert rev.name == f"demo-{record_type.replace('_', '-')}" and rev.revision == "1"
    assert len(rev.content_sha256) == 64
    assert rev.source == "native"


def test_cr_r2_an_existing_ref_with_different_content_is_refused_and_the_hash_recomputes_equal():
    """CR-R2"""
    first = build(draft())
    again = build(draft())
    assert again.content_sha256 == first.content_sha256
    assert records.canonical_sha256(first) == first.content_sha256
    changed = build(draft(title="something else"))
    with pytest.raises(Refused) as exc:
        records.check_not_conflicting(changed, existing=first)
    assert exc.value.code == "ref_conflict"
    records.check_not_conflicting(again, existing=first)  # same content: no conflict


@pytest.mark.parametrize("bad", ["demo@1", "corral:Demo@1", "corral:demo", "corral:demo@a b",
                                 "corral:a/b/c@1", "corral:demo@1@2", "corral:-demo@1",
                                 "corral:" + "x" * 201 + "@1", "corral:demo@" + "r" * 101])
def test_cr_r3_a_ref_outside_the_grammar_is_refused(bad):
    """CR-R3"""
    with pytest.raises(Refused) as exc:
        refs.parse(bad)
    assert exc.value.code == "bad_ref"


@pytest.mark.parametrize("good", ["corral:demo@1", "corral:site-a/dmd-surrogate@build-9",
                                  "corral:llm-qwen3@sha.0f3a", "corral:x2@2026-12-02T10:00Z"])
def test_cr_r3_a_valid_ref_round_trips(good):
    """CR-R3"""
    ref = refs.parse(good)
    assert refs.format_ref(ref.name, ref.revision) == good


def test_cr_r4_kind_fields_failing_the_schema_are_refused_naming_the_path():
    """CR-R4"""
    reg = registry_with(widget_kind())
    d = draft(kind="test:widget")
    d["kind_fields"]["size"] = 0
    with pytest.raises(Refused) as exc:
        build(d, reg)
    assert exc.value.code == "kind_fields_invalid"
    assert exc.value.path == "kind_fields.size"


def test_cr_r4_core_fields_are_checked_too():
    """CR-R4"""
    d = draft("code")
    d["kind_fields"]["core"] = {}
    with pytest.raises(Refused) as exc:
        build(d)
    assert exc.value.code == "kind_fields_invalid"
    assert exc.value.path.startswith("kind_fields.core")


@pytest.mark.parametrize("core_name", ["ref", "labels", "artifacts", "core", "owner"])
def test_cr_r5_a_kind_schema_naming_a_core_field_is_rejected(core_name):
    """CR-R5"""
    schema = {"type": "object", "properties": {core_name: {"type": "string"}}}
    with pytest.raises(kinds.KindError):
        registry_with(widget_kind(schema=schema))


def test_cr_r6_a_record_of_an_unregistered_kind_is_refused():
    """CR-R6"""
    with pytest.raises(Refused) as exc:
        build(draft(kind="test:nobody"))
    assert exc.value.code == "unknown_kind"


def test_cr_r6_a_kind_that_does_not_extend_the_record_type_is_refused():
    """CR-R6"""
    reg = registry_with(widget_kind())
    with pytest.raises(Refused) as exc:
        build(draft("code", kind="test:widget"), reg)
    assert exc.value.code == "unknown_kind"


def test_cr_r7_a_caller_that_supplies_a_derived_field_is_refused():
    """CR-R7"""
    reg = registry_with(widget_kind())
    d = draft(kind="test:widget")
    d["kind_fields"].update(size=3, score=0.9)
    with pytest.raises(Refused) as exc:
        build(d, reg)
    assert exc.value.code == "derived_supplied"
    d = draft(kind="test:widget", derived={"anything": 1})
    d["kind_fields"]["size"] = 3
    with pytest.raises(Refused) as exc:
        build(d, reg)
    assert exc.value.code == "derived_supplied"


def test_cr_r7_a_core_derived_field_is_refused():
    """CR-R7: the execution target's ``reach`` is derived (spec 2.4)."""
    d = draft("execution_target")
    d["kind_fields"]["core"]["reach"] = {"class": "node"}
    with pytest.raises(Refused) as exc:
        build(d)
    assert exc.value.code == "derived_supplied"


def test_cr_r8_a_revision_checked_at_version_1_still_reads_after_version_2():
    """CR-R8"""
    reg = registry_with(widget_kind(1))
    d = draft(kind="test:widget")
    d["kind_fields"]["size"] = 3
    old = build(d, reg)
    assert old.kind_schema_version == 1
    stricter = {"type": "object", "properties": {"size": {"type": "integer"}, "mass": {"type": "number"}},
                "required": ["size", "mass"]}
    reg.register(widget_kind(2, schema=stricter))
    assert reg.get("test:widget").schema_version == 2
    back = records.Revision.from_dict(old.to_dict())
    assert back == old and back.kind_schema_version == 1
    with pytest.raises(Refused):
        build(d, reg)  # a new registration is checked at version 2


def test_a_kind_version_must_rise_on_change():
    reg = registry_with(widget_kind(1))
    with pytest.raises(kinds.KindError):
        reg.register(widget_kind(1, schema={"type": "object", "properties": {"other": {"type": "string"}}}))


def test_only_core_kinds_use_the_axiom_namespace():
    with pytest.raises(kinds.KindError):
        kinds.KindRegistry().register(widget_kind(id="axiom:widget"))
    kinds.KindRegistry().register(widget_kind(id="axiom:widget"), core=True)


# -- artifact pointers ------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["weights", "environment", "package", "input", "validation-report",
                                  "checkpoint", "source"])
def test_cr_p1_a_pointer_without_sha256_is_refused_except_for_endpoint(role):
    """CR-P1"""
    d = draft(artifacts=[{"role": role, "uri": "s3://bucket/x"}])
    with pytest.raises(Refused) as exc:
        build(d)
    assert exc.value.code == "pointer_invalid"
    d = draft(artifacts=[{"role": role, "uri": "s3://bucket/x", "sha256": HASH}])
    with pytest.raises(Refused) as exc:
        build(d)
    assert exc.value.code == "pointer_invalid"  # bytes is required when sha256 is set
    build(draft(artifacts=[{"role": role, "uri": "s3://bucket/x", "sha256": HASH, "bytes": 10}]))


def test_cr_p1_a_pointer_with_an_unknown_scheme_or_role_is_refused():
    """CR-P1"""
    for pointer in ({"role": "weights", "uri": "ftp://x", "sha256": HASH, "bytes": 1},
                    {"role": "mystery", "uri": "file:///x", "sha256": HASH, "bytes": 1}):
        with pytest.raises(Refused) as exc:
            build(draft(artifacts=[pointer]))
        assert exc.value.code == "pointer_invalid"


def test_cr_p2_an_artifact_whose_size_or_hash_differs_is_refused_and_nothing_loads(tmp_path):
    """CR-P2"""
    blob = tmp_path / "weights.bin"
    blob.write_bytes(b"0123456789")
    good = hashlib.sha256(b"0123456789").hexdigest()
    loaded: list[bytes] = []
    ok = records.ArtifactPointer(role="weights", uri=blob.as_uri(), sha256=good, bytes=10)
    loaded.append(records.read_checked(ok, blob))
    assert loaded == [b"0123456789"]
    for wrong in (records.ArtifactPointer(role="weights", uri=blob.as_uri(), sha256=good, bytes=11),
                  records.ArtifactPointer(role="weights", uri=blob.as_uri(), sha256=HASH, bytes=10)):
        with pytest.raises(Refused) as exc:
            loaded.append(records.read_checked(wrong, blob))
        assert exc.value.code == "artifact_mismatch"
    assert len(loaded) == 1


def test_cr_p4_a_hosted_endpoint_is_one_endpoint_pointer_with_no_hash():
    """CR-P4"""
    rev = build(draft("execution_target", artifacts=[{"role": "endpoint", "uri": "https://api.example.com/v1"}]))
    (pointer,) = rev.artifacts
    assert pointer.role == "endpoint" and pointer.sha256 is None and pointer.bytes is None


def test_the_record_holds_no_content():
    """Spec 2.3: a pointer has no field for artifact bytes."""
    assert set(records.ArtifactPointer.__dataclass_fields__) == {
        "role", "uri", "sha256", "bytes", "signature", "media_type"}


# -- lifecycle ----------------------------------------------------------------------------------


def _staging(actor_kind="human", approval=None):
    plan = lifecycle.plan("corral:demo@1", "validated", "staged", by="@ana:site", actor_kind=actor_kind,
                          evidence=["eval:1"])
    return plan, approval


@pytest.mark.parametrize("actor_kind", ["agent", "chain", "service"])
def test_cr_l1_an_agent_or_chain_moving_a_revision_to_staged_is_refused(actor_kind):
    """CR-L1"""
    plan, _ = _staging(actor_kind)
    with pytest.raises(Refused) as exc:
        lifecycle.apply(plan, approval={"attestation_id": "att-1", "plan_hash": plan.plan_hash}, now=NOW)
    assert exc.value.code == "person_required"


def test_cr_l2_a_promotion_needs_an_approval_matching_the_plan_hash():
    """CR-L2"""
    plan, _ = _staging()
    for approval in (None, {"attestation_id": "att-1", "plan_hash": "0" * 64}, {"plan_hash": plan.plan_hash}):
        with pytest.raises(Refused) as exc:
            lifecycle.apply(plan, approval=approval, now=NOW)
        assert exc.value.code == "approval_missing"
    t = lifecycle.apply(plan, approval={"attestation_id": "att-1", "plan_hash": plan.plan_hash}, now=NOW)
    assert t.to_state == "staged" and t.approval == "att-1" and t.by == "@ana:site"


def test_cr_l3_a_withdrawal_without_a_reason_is_refused():
    """CR-L3"""
    plan = lifecycle.plan("corral:demo@1", "staged", "withdrawn", by="@bo:site", actor_kind="human")
    with pytest.raises(Refused) as exc:
        lifecycle.apply(plan, now=NOW)
    assert exc.value.code == "reason_required"
    plan = lifecycle.plan("corral:demo@1", "staged", "withdrawn", by="@bo:site", actor_kind="human",
                          reason="regressed on the holdout set")
    assert lifecycle.apply(plan, now=NOW).reason == "regressed on the holdout set"


def test_cr_l4_transitions_are_append_only():
    """CR-L4: a history is a tuple of frozen transitions; it only grows."""
    t = lifecycle.registered("corral:demo@1", by="@agent:site", now=NOW)
    history = lifecycle.History((t,))
    with pytest.raises((AttributeError, TypeError)):
        t.to_state = "staged"  # type: ignore[misc]
    with pytest.raises(TypeError):
        history.items[0] = t  # type: ignore[index]
    plan = lifecycle.plan("corral:demo@1", "candidate", "verified", by="@agent:site", actor_kind="agent",
                          evidence=["check:1"])
    longer = history.append(lifecycle.apply(plan, now=NOW))
    assert longer.items[:1] == history.items and longer.state == "verified"
    with pytest.raises(Refused) as exc:
        history.append(lifecycle.apply(lifecycle.plan(
            "corral:demo@1", "verified", "validated", by="@agent:site", actor_kind="agent"), now=NOW))
    assert exc.value.code == "illegal_transition"  # from-state does not match the history


def test_cr_l4_illegal_transitions_are_refused():
    """CR-L4"""
    with pytest.raises(Refused) as exc:
        lifecycle.plan("corral:demo@1", "candidate", "staged", by="@ana:site", actor_kind="human")
    assert exc.value.code == "illegal_transition"
    with pytest.raises(Refused):
        lifecycle.plan("corral:demo@1", "withdrawn", "candidate", by="@ana:site", actor_kind="human")


def test_cr_l5_staging_a_new_revision_supersedes_the_earlier_one_for_the_same_name_and_scope():
    """CR-L5"""
    staged = {"corral:demo@1": "staged", "corral:demo@0": "superseded", "corral:other@1": "staged"}
    out = lifecycle.supersede("corral:demo@2", states=staged, by="@ana:site", now=NOW)
    assert [(t.ref, t.from_state, t.to_state) for t in out] == [("corral:demo@1", "staged", "superseded")]
    assert out[0].evidence == ("corral:demo@2",)


def test_the_states_are_the_spec_states():
    assert lifecycle.STATES == ("candidate", "verified", "validated", "staged", "superseded", "withdrawn")
    assert frozenset({"staged"}) == lifecycle.SERVABLE
