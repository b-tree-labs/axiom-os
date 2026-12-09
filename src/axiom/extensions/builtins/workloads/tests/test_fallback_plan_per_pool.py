# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""PRD workloads section 14, decision 2: a fallback plan per pool, with a per-repository override."""

from __future__ import annotations

import dataclasses

import pytest

from axiom.extensions.builtins.workloads import (
    DEFAULT_FALLBACK,
    FallbackAction,
    FallbackPlan,
    resolve_fallback,
)


def test_fallback_the_default_is_the_forges_hosted_runners():
    assert DEFAULT_FALLBACK is FallbackAction.FORGE_HOSTED_RUNNERS
    assert FallbackPlan(pool="example-org").default is DEFAULT_FALLBACK
    got = resolve_fallback([], pool="example-org", repository="example-org/app")
    assert got.action is FallbackAction.FORGE_HOSTED_RUNNERS and got.source == "default"


def test_fallback_a_pool_declares_its_own_plan():
    plans = [FallbackPlan(pool="example-org", default=FallbackAction.NONE)]
    got = resolve_fallback(plans, pool="example-org", repository="example-org/app")
    assert got.action is FallbackAction.NONE and got.source == "pool"
    other = resolve_fallback(plans, pool="another-org", repository="another-org/app")
    assert other.action is DEFAULT_FALLBACK and other.source == "default"


def test_fallback_a_repository_overrides_its_pool():
    plans = [
        FallbackPlan(
            pool="example-org",
            default=FallbackAction.FORGE_HOSTED_RUNNERS,
            repositories={"example-org/private-app": FallbackAction.NONE},
        )
    ]
    private = resolve_fallback(plans, pool="example-org", repository="example-org/private-app")
    assert private.action is FallbackAction.NONE and private.source == "repository"
    public = resolve_fallback(plans, pool="example-org", repository="example-org/app")
    assert public.action is FallbackAction.FORGE_HOSTED_RUNNERS and public.source == "pool"


def test_fallback_every_resolution_can_be_recorded():
    got = resolve_fallback([], pool="example-org", repository="example-org/app")
    assert got.to_dict() == {
        "pool": "example-org",
        "repository": "example-org/app",
        "action": "forge_hosted_runners",
        "source": "default",
    }


def test_fallback_a_malformed_plan_is_refused():
    with pytest.raises(ValueError):
        FallbackPlan(pool="")
    with pytest.raises(ValueError):
        FallbackPlan(pool="example-org", repositories={"example-org/app": "somewhere"})  # type: ignore[dict-item]
    with pytest.raises(ValueError):
        resolve_fallback(
            [FallbackPlan(pool="example-org"), FallbackPlan(pool="example-org")],
            pool="example-org",
            repository="example-org/app",
        )  # two plans for one pool: which wins is never guessed


def test_fallback_a_plan_is_data_and_frozen():
    plan = FallbackPlan(pool="example-org", repositories={"example-org/app": FallbackAction.NONE})
    with pytest.raises(dataclasses.FrozenInstanceError):
        plan.pool = "x"  # type: ignore[misc]
    with pytest.raises(TypeError):
        plan.repositories["example-org/app"] = FallbackAction.FORGE_HOSTED_RUNNERS  # type: ignore[index]
