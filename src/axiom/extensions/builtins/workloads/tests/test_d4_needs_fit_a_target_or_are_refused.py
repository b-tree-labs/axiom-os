# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D4: needs and an execution target in the same terms; one fit or a refusal with its fix."""

from __future__ import annotations

import dataclasses
from dataclasses import replace

import pytest

from axiom.extensions.builtins.workloads import (
    Egress,
    ExecutionTarget,
    Isolation,
    Needs,
    Placement,
    Reach,
    Resources,
    fits,
    match,
)
from axiom.governance.classification import Classification

PKG = Egress("packages.example.org:443", "fetch dependencies")

NEEDS = Needs(
    kind="build.job",
    classification=Classification.INTERNAL,
    reach=Reach.SITE,
    resources=Resources(
        cpu_cores=4, memory_mb=8_000, disk_mb=20_000, wall_clock_seconds=1_800
    ),
    isolation=Isolation.CONTAINER,
)

TARGET = ExecutionTarget(
    id="node-a/capacity",
    placement=Placement.LOCAL,
    kinds=("build.job",),
    classification=Classification.INTERNAL,
    reach=Reach.NODE,
    resources=Resources(
        cpu_cores=8, memory_mb=16_000, disk_mb=50_000, wall_clock_seconds=3_600
    ),
    cap=Resources(
        cpu_cores=16, memory_mb=32_000, disk_mb=100_000, wall_clock_seconds=3_600,
        gpu_count=2, compute_hours=10,
    ),
    isolation=(Isolation.CONTAINER,),
    egress=(PKG,),
)


def _codes(fit):
    return [r.code for r in fit.refusals]


def test_d4_needs_and_target_state_the_same_properties():
    shared = {
        "classification", "reach", "resources", "isolation", "egress", "data_readable",
    }
    needs = {f.name for f in dataclasses.fields(Needs)}
    target = {f.name for f in dataclasses.fields(ExecutionTarget)}
    assert shared <= needs and shared <= target
    assert {"kind", "controlled_code"} <= needs
    assert {"kinds", "requires_controlled_execution", "placement", "cap"} <= target
    assert [r.value for r in Reach] == ["node", "enclosure", "site", "outside"]
    assert [i.value for i in Isolation] == ["process", "container", "vm"]
    assert [p.value for p in Placement] == ["local", "site", "hosted", "peer"]
    assert {f.name for f in dataclasses.fields(Resources)} == {
        "cpu_cores", "memory_mb", "disk_mb", "wall_clock_seconds", "gpu_count", "compute_hours",
    }


def test_d4_needs_and_targets_are_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        NEEDS.kind = "x"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        TARGET.cap = Resources()  # type: ignore[misc]


def test_d4_a_workload_reads_no_data_and_reaches_no_address_unless_it_says_so():
    assert NEEDS.data_readable == () and NEEDS.egress == ()
    assert TARGET.data_readable == ()


def test_d4_a_workload_inside_every_limit_fits():
    fit = fits(NEEDS, TARGET)
    assert fit.ok and fit.refusals == () and fit.target_id == TARGET.id


@pytest.mark.parametrize(
    ("needs", "target", "code"),
    [
        (replace(NEEDS, kind="publish.mirror"), TARGET, "kind_not_accepted"),
        (replace(NEEDS, classification=Classification.REGULATED), TARGET, "above_classification_ceiling"),
        (replace(NEEDS, classification=Classification.CONTROLLED), TARGET, "above_classification_ceiling"),
        (replace(NEEDS, controlled_code=True), TARGET, "controlled_code_needs_controlled_execution"),
        (replace(NEEDS, reach=Reach.NODE), replace(TARGET, reach=Reach.SITE), "reach_wider_than_allowed"),
        (replace(NEEDS, reach=Reach.SITE), replace(TARGET, reach=Reach.OUTSIDE), "reach_wider_than_allowed"),
        (replace(NEEDS, isolation=Isolation.VM), TARGET, "isolation_not_available"),
        (replace(NEEDS, resources=replace(NEEDS.resources, cpu_cores=9)), TARGET, "above_ceiling.cpu_cores"),
        (replace(NEEDS, resources=replace(NEEDS.resources, memory_mb=16_001)), TARGET, "above_ceiling.memory_mb"),
        (replace(NEEDS, resources=replace(NEEDS.resources, disk_mb=50_001)), TARGET, "above_ceiling.disk_mb"),
        (
            replace(NEEDS, resources=replace(NEEDS.resources, wall_clock_seconds=3_601)),
            TARGET,
            "above_ceiling.wall_clock_seconds",
        ),
        (replace(NEEDS, resources=replace(NEEDS.resources, gpu_count=1)), TARGET, "above_ceiling.gpu_count"),
        (
            replace(NEEDS, resources=replace(NEEDS.resources, compute_hours=0.5)),
            TARGET,
            "above_ceiling.compute_hours",
        ),
        (
            NEEDS,
            replace(TARGET, cap=replace(TARGET.cap, cpu_cores=2)),
            "above_cap.cpu_cores",
        ),
        (replace(NEEDS, egress=(Egress("203.0.113.9:22", "copy results out"),)), TARGET, "egress_not_allowed"),
        (
            replace(NEEDS, egress=(Egress(PKG.address, "publish the repository"),)),
            TARGET,
            "egress_not_allowed",
        ),
        (replace(NEEDS, data_readable=("gold.readings",)), TARGET, "data_not_readable"),
    ],
)
def test_d4_a_workload_above_any_limit_is_refused_with_a_code_and_a_fix(needs, target, code):
    fit = fits(needs, target)
    assert not fit.ok
    assert _codes(fit) == [code]
    refusal = fit.refusals[0]
    assert refusal.why and refusal.fix and refusal.target_id == target.id
    assert refusal.to_unmet() == {"id": code, "why": refusal.why, "fix": refusal.fix}


def test_d4_every_limit_is_checked_not_only_the_first():
    needs = replace(
        NEEDS,
        kind="publish.mirror",
        classification=Classification.CONTROLLED,
        controlled_code=True,
        isolation=Isolation.VM,
        resources=replace(NEEDS.resources, cpu_cores=99, gpu_count=1),
        data_readable=("gold.readings",),
    )
    assert set(_codes(fits(needs, TARGET))) == {
        "kind_not_accepted",
        "above_classification_ceiling",
        "controlled_code_needs_controlled_execution",
        "isolation_not_available",
        "above_ceiling.cpu_cores",
        "above_cap.cpu_cores",
        "above_ceiling.gpu_count",
        "data_not_readable",
    }


def test_d4_a_controlled_code_fits_only_a_target_that_requires_controlled_execution():
    controlled = replace(NEEDS, controlled_code=True)
    assert not fits(controlled, TARGET).ok
    assert fits(controlled, replace(TARGET, requires_controlled_execution=True)).ok


def test_d4_allowed_egress_and_readable_data_fit_when_the_target_allows_them():
    needs = replace(NEEDS, egress=(PKG,), data_readable=("gold.training_set@3",))
    target = replace(TARGET, data_readable=("gold.training_set@3",))
    assert fits(needs, target).ok


def test_d4_limits_are_declared_numbers_and_never_negative():
    with pytest.raises(ValueError):
        Resources(cpu_cores=-1)
    with pytest.raises(ValueError):
        Egress("", "fetch dependencies")
    with pytest.raises(ValueError):
        Egress("packages.example.org:443", "")  # an address always states its purpose


def test_d4_match_returns_the_one_target_that_fits():
    wide = replace(TARGET, id="queue-b", placement=Placement.SITE, reach=Reach.OUTSIDE)
    got = match(NEEDS, [wide, TARGET])
    assert got.ok and got.target is TARGET and got.refusals == ()


def test_d4_match_prefers_the_narrowest_reach_then_a_local_target():
    site = replace(TARGET, id="queue-b", placement=Placement.SITE, reach=Reach.SITE)
    assert match(NEEDS, [site, TARGET]).target is TARGET
    local = replace(TARGET, id="node-a/other", reach=Reach.SITE)
    assert match(NEEDS, [site, local]).target is local


def test_d4_match_refuses_when_nothing_fits_and_says_why_for_each_target():
    small = replace(TARGET, id="node-b/capacity", resources=Resources(cpu_cores=1))
    got = match(replace(NEEDS, kind="publish.mirror"), [TARGET, small])
    assert not got.ok and got.target is None
    assert got.code == "no_target_fits" and got.fix
    assert {r.target_id for r in got.refusals} == {TARGET.id, small.id}
    assert "kind_not_accepted" in {r.code for r in got.refusals}


def test_d4_match_refuses_with_no_targets_at_all():
    got = match(NEEDS, [])
    assert not got.ok and got.code == "no_target" and got.fix


def test_d4_match_never_falls_back_silently_when_two_targets_are_equally_good():
    twin = replace(TARGET, id="node-b/capacity")
    got = match(NEEDS, [TARGET, twin])
    assert not got.ok and got.target is None
    assert got.code == "no_single_best_target" and got.fix
    assert TARGET.id in got.why and twin.id in got.why


def test_d4_match_never_picks_a_target_that_does_not_fit_because_it_is_the_only_one():
    got = match(replace(NEEDS, controlled_code=True), [TARGET])
    assert got.target is None and got.code == "no_target_fits"
