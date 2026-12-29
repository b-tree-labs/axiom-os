# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D8 and the PRD's kind table: workload kinds are declared, each with two schemas."""

from __future__ import annotations

import dataclasses

import pytest

from axiom.extensions.builtins.agents.a2a.vocabulary import parse_principal
from axiom.extensions.builtins.workloads import (
    DECLARED_KINDS,
    FIRST_RELEASE_KINDS,
    KindError,
    KindRegistry,
    UnknownKind,
    WorkloadKind,
    declared_kinds,
)

OBJECT = {"type": "object", "properties": {}, "additionalProperties": False}


def _kind(name="review.change", **kw):
    args = dict(
        name=name, steward="@reviewer", summary="review one change",
        input_schema=OBJECT, output_schema=OBJECT,
    )
    args.update(kw)
    return WorkloadKind(**args)


def test_d8_a_kind_has_a_name_a_steward_and_two_schemas():
    assert {"name", "steward", "input_schema", "output_schema"} <= {
        f.name for f in dataclasses.fields(WorkloadKind)
    }
    with pytest.raises(dataclasses.FrozenInstanceError):
        _kind().name = "x"  # type: ignore[misc]


@pytest.mark.parametrize(
    "bad",
    [
        dict(name="Build Job"),
        dict(name="build"),  # a kind is namespaced: <area>.<what>
        dict(name=""),
        dict(steward="rivet"),  # a steward is a principal
        dict(input_schema={"type": "string"}),
        dict(output_schema={}),
        dict(input_schema=None),
    ],
)
def test_d8_a_malformed_kind_is_refused(bad):
    with pytest.raises(KindError):
        _kind(**bad)


def test_d8_the_registry_holds_each_kind_once_and_refuses_an_unknown_one():
    reg = KindRegistry()
    kind = reg.register(_kind())
    assert reg.get("review.change") is kind and "review.change" in reg
    assert reg.names() == ("review.change",)
    with pytest.raises(KindError):
        reg.register(_kind())
    with pytest.raises(UnknownKind) as exc:
        reg.get("review.everything")
    assert "review.change" in str(exc.value)  # the refusal names what is declared
    assert "review.everything" not in reg


def test_d8_build_job_is_declared_with_real_schemas():
    reg = declared_kinds()
    job = reg.get("build.job")
    assert job.first_release and job.steward == "@rivet"
    assert parse_principal(job.steward).name == "rivet"
    assert job.input_schema["type"] == "object"
    assert {"repository", "head_sha", "job"} <= set(job.input_schema["required"])
    assert job.input_schema["additionalProperties"] is False
    assert "conclusion" in job.output_schema["required"]
    assert FIRST_RELEASE_KINDS == ("build.job",)


def test_d8_the_contract_carries_every_kind_in_the_design_from_the_start():
    assert {k.name for k in DECLARED_KINDS} == {
        "build.job", "build.batch", "publish.mirror", "agent.work", "fix.attempt",
        "compute.run", "data.assemble", "compute.train", "compute.validate",
    }
    # Serving a model and registering a candidate are not hosted work.
    assert not {k.name for k in DECLARED_KINDS} & {"model.serve", "registry.register"}
    later = [k for k in DECLARED_KINDS if not k.first_release]
    assert len(later) == 8 and all(k.input_schema["type"] == "object" for k in later)


def test_d8_declared_schemas_cannot_be_changed_through_the_registry():
    job = declared_kinds().get("build.job")
    with pytest.raises(TypeError):
        job.input_schema["required"] = []  # type: ignore[index]
    assert declared_kinds() is not declared_kinds()  # each caller gets its own registry
