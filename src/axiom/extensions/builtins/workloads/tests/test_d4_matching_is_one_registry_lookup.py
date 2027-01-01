# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D4: matching is a registry lookup. Workloads attaches its ``fits()`` and ``match()``
as the execution-target kind's strict policy; the request body is the workload's needs; one
lookup, one receipt. The registry's core imports nothing of workloads."""

from __future__ import annotations

import ast
from datetime import timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins import corral
from axiom.extensions.builtins.corral import lifecycle, sources
from axiom.extensions.builtins.corral.kinds import KindRegistry, KindSpec
from axiom.extensions.builtins.corral.lookup import StrictRequest, lookup
from axiom.extensions.builtins.corral.records import Revision
from axiom.extensions.builtins.workloads import Isolation, Placement, Reach, corral_policy
from axiom.extensions.builtins.workloads.corral_policy import (
    KIND,
    corral_matcher,
    request_body,
    strict_policy,
    target_from_revision,
    targets_in,
)

from .a1_support import NOW, Bench, envelope, needs


class Sink:
    def __init__(self):
        self.receipts = []

    def write(self, receipt):
        self.receipts.append(dict(receipt))


def _kinds():
    # The registry's own execution-target kind is a later slice of the registry. This stands in
    # for it with the same id and policy, so the test exercises the real lookup.
    reg = KindRegistry.with_core()
    reg.register(
        KindSpec(id=KIND, record_types=("execution_target",), schemas={"execution_target": {"type": "object"}},
                 schema_version=1, policy="strict", title="A target workloads are placed on"),
        core=True,
    )
    reg.attach(KIND, strict=strict_policy)
    return reg


def _revision(name, *, placement="local", reach="node", reach_state="verified", checked=NOW, **fields):
    ref = f"corral:execution-target/{name}@1"
    kind_fields = {
        "core": {"executor": "node", "placement": placement},
        "pool": "example-org",
        "accepts_kinds": ["build.job"],
        "classification_ceiling": "internal",
        "resources": {"cpu_cores": 8, "memory_mb": 16384, "disk_mb": 50000, "wall_clock_seconds": 3600},
        "cap": {"cpu_cores": 4, "memory_mb": 8192, "disk_mb": 40000},
        "isolation": ["container"],
        **fields,
    }
    rev = Revision(
        ref=ref, record_type="execution_target", kind=KIND, kind_schema_version=1, name=name, revision="1",
        title=name, owner="@pat:example-org", content_sha256="0" * 64, created_at=NOW, created_by="@pat:example-org",
        kind_fields=kind_fields,
        derived={"reach": {"class": reach, "state": reach_state, "receipt": "r-1", "checked_at": checked.isoformat()}},
    )
    staged = lifecycle.Transition(ref=ref, from_state="verified", to_state="staged", by="@pat:example-org", at=NOW)
    return sources.Entry(revision=rev, transitions=(staged,))


def _catalog(*entries, verified=True):
    return sources.Catalog([sources.MemorySource("site", list(entries), verified=verified)], _kinds())


def test_d4_the_registry_s_core_imports_nothing_of_workloads():
    root = Path(corral.__file__).parent
    for path in root.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            module = getattr(node, "module", None) or ""
            names = [a.name for a in getattr(node, "names", [])] if isinstance(node, ast.Import) else []
            assert "workloads" not in module and not any("workloads" in n for n in names), path.name


def test_d4_workloads_registers_its_match_as_the_execution_target_kind_s_strict_policy():
    assert corral_policy.register() is True
    assert sources._POLICIES[KIND]["strict"] is strict_policy
    # Until the registry ships that kind, attaching is a no-op and nothing breaks.
    assert sources.default_kinds() is not None


def test_d4_a_registry_record_reads_as_a_target_in_the_fields_the_registry_holds():
    t = target_from_revision(_revision("node-a", egress=[{"address": "forge.example", "purpose": "fetch"}],
                                       data_readable=["cache"], authorized_persons_ref="runlist:a").revision, NOW)
    assert t.id == "corral:execution-target/node-a@1" and t.pool == "example-org"
    assert t.placement is Placement.LOCAL and t.kinds == ("build.job",) and t.classification.value == "internal"
    assert t.resources.cpu_cores == 8 and t.cap.cpu_cores == 4 and t.cap.wall_clock_seconds == 0
    assert [i.value for i in t.isolation] == ["container"] and t.authorized_persons_ref == "runlist:a"
    assert t.reach is Reach.NODE and t.reach_state == "verified" and t.effective_reach is Reach.NODE


@pytest.mark.parametrize(
    ("state", "checked"), [("unverified", NOW), ("verified", NOW - timedelta(hours=2))]
)
def test_d4_a_reach_that_is_not_verified_reads_as_outside_and_is_refused(state, checked):
    entry = _revision("node-a", reach_state=state, checked=checked)
    t = target_from_revision(entry.revision, NOW)
    assert t.reach_state in ("unverified", "stale") and t.effective_reach is Reach.OUTSIDE
    sink = Sink()
    result = lookup(StrictRequest(KIND, request_body(needs())), catalog=_catalog(entry), sink=sink, now=NOW)
    assert result.decision == "refuse" and result.reason == "no_qualified_revision"
    assert any("reach_wider_than_allowed" in w for w in result.warnings)
    # The negative control: the same target with a fresh, verified reach is selected.
    ok = lookup(StrictRequest(KIND, request_body(needs())), catalog=_catalog(_revision("node-a")), sink=sink, now=NOW)
    assert ok.decision == "select" and ok.target == "corral:execution-target/node-a@1"


def test_d4_one_lookup_writes_one_receipt_whose_request_body_is_the_needs():
    sink = Sink()
    result = lookup(
        StrictRequest(KIND, request_body(needs())), catalog=_catalog(_revision("a"), _revision("b", placement="site")),
        sink=sink, now=NOW,
    )
    assert result.decision == "select" and result.target.endswith("/a@1")
    assert len(sink.receipts) == 1 and sink.receipts[0]["receipt"] == result.receipt
    assert sink.receipts[0]["request"]["body"]["needs"]["kind"] == "build.job"
    assert {s["target"]: s["fits"] for s in result.scores} == {
        "corral:execution-target/a@1": True, "corral:execution-target/b@1": True,
    }


def test_d4_a_tie_is_refused_by_the_lookup_and_names_the_tied_targets():
    sink = Sink()
    result = lookup(StrictRequest(KIND, request_body(needs())), catalog=_catalog(_revision("a"), _revision("b")),
                    sink=sink, now=NOW)
    assert result.decision == "refuse" and len(sink.receipts) == 1
    assert any(w.startswith("no_single_best_target") and "/a@1" in w and "/b@1" in w for w in result.warnings)
    # Free capacity, measured by the caller and sent with the needs, breaks it.
    body = request_body(needs(), free={"corral:execution-target/a@1": 0.2, "corral:execution-target/b@1": 0.9})
    assert lookup(StrictRequest(KIND, body), catalog=_catalog(_revision("a"), _revision("b")), sink=sink, now=NOW).target.endswith("/b@1")


def test_d4_admission_places_through_one_registry_lookup_and_records_its_receipt():
    catalog = _catalog(_revision("a"), _revision("b", placement="site"))
    sink = Sink()
    bench = Bench(*targets_in(catalog, NOW))
    result = bench.admit(envelope(), matcher=corral_matcher(catalog, sink, now=lambda: NOW))
    assert result.status == "working" and result.target_id == "corral:execution-target/a@1"
    assert len(sink.receipts) == 1
    assert result.receipt.evidence[-1]["receipt"] == sink.receipts[0]["receipt"]
    # A refusal is one lookup and one receipt too.
    refused = bench.admit(envelope("k2", needs=needs(isolation=Isolation.VM)),
                          matcher=corral_matcher(catalog, sink, now=lambda: NOW))
    assert refused.status == "rejected" and len(sink.receipts) == 2
    assert "isolation_not_available" in [u["id"] for u in refused.unmet()]


def test_d4_a_record_from_a_copy_that_is_not_verified_is_never_a_candidate():
    sink = Sink()
    result = lookup(StrictRequest(KIND, request_body(needs())), catalog=_catalog(_revision("a"), verified=False),
                    sink=sink, now=NOW)
    assert result.decision == "refuse" and result.reason == "copy_unverified"
