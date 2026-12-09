# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-20261207-1637 D1: one policy type, seven dials closed by default, forced settings."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

import pytest

from axiom.infra.sandbox import (
    Attach,
    Lifetime,
    Limits,
    Mount,
    PolicyRefused,
    SandboxPolicy,
    State,
    Tier,
)

SOON = datetime(2027, 1, 1, tzinfo=UTC)


def test_the_default_policy_is_sealed_on_every_dial():
    p = SandboxPolicy().check()
    assert p.tier is Tier.PROCESS and p.lifetime is Lifetime.CALL and p.state is State.NONE
    assert p.egress == () and p.credentials == () and p.devices == ()
    assert p.attach is Attach.NOBODY and p.dial_class() == "sealed"


def test_a_policy_has_no_field_that_could_carry_a_credential_or_an_environment():
    names = {f.name for f in dataclasses.fields(SandboxPolicy)}
    assert not names & {"env", "environment", "secrets", "dsn", "token", "password"}


@pytest.mark.parametrize(
    "name",
    ["cpu_cores", "memory_mb", "processes", "wall_clock_seconds", "scratch_mb", "reply_bytes"],
)
def test_there_is_no_unlimited(name):
    with pytest.raises(PolicyRefused, match=name):
        SandboxPolicy(limits=dataclasses.replace(Limits(), **{name: 0})).check()


@pytest.mark.parametrize(
    ("policy", "why"),
    [
        (SandboxPolicy(model_driven=True, egress=("example.org",)), "kernel tier"),
        (SandboxPolicy(credentials=("mail",)), "egress"),
        (SandboxPolicy(state=State.KEPT), "persistent lifetime"),
        (SandboxPolicy(lifetime=Lifetime.PERSISTENT, expires_at=SOON), "owner"),
        (SandboxPolicy(lifetime=Lifetime.PERSISTENT, owner="@a"), "expiry"),
        (
            SandboxPolicy(
                lifetime=Lifetime.PERSISTENT, owner="@a", expires_at=datetime(2027, 1, 1)
            ),
            "zone",
        ),
        (SandboxPolicy(attach=Attach.WATCH), "consent"),
        (SandboxPolicy(egress=("*", "example.org")), "not both"),
        (SandboxPolicy(mounts=(Mount("a", "/x"), Mount("a", "/y"))), "unique"),
        (SandboxPolicy(mounts=(Mount("a/b", "/x"),)), "plain name"),
        (SandboxPolicy(mounts=(Mount("a", ""),)), "source"),
    ],
)
def test_a_combination_that_must_not_hold_is_refused_and_says_why(policy, why):
    with pytest.raises(PolicyRefused, match=why):
        policy.check()


def test_the_forced_settings_pass_when_they_hold():
    SandboxPolicy(model_driven=True, egress=("example.org",), tier=Tier.KERNEL).check()
    SandboxPolicy(
        lifetime=Lifetime.PERSISTENT,
        state=State.KEPT,
        owner="@a",
        expires_at=SOON,
        attach=Attach.TAKE_OVER,
        attach_consent="@a 2026-12-08",
    ).check()


@pytest.mark.parametrize(
    ("policy", "cls"),
    [
        (SandboxPolicy(egress=("example.org",)), "egress"),
        (
            SandboxPolicy(lifetime=Lifetime.PERSISTENT, owner="@a", expires_at=SOON, egress=("*",)),
            "persistent",
        ),
        (SandboxPolicy(attach=Attach.WATCH, attach_consent="@a", egress=("*",)), "attached"),
    ],
)
def test_the_most_open_dial_names_the_class_the_probe_must_pass_for(policy, cls):
    assert policy.check().dial_class() == cls


def test_a_kernel_tier_runtime_meets_either_policy_and_a_process_tier_one_only_its_own():
    assert SandboxPolicy().accepts(Tier.PROCESS) and SandboxPolicy().accepts(Tier.KERNEL)
    assert SandboxPolicy(tier=Tier.KERNEL).accepts(Tier.KERNEL)
    assert not SandboxPolicy(tier=Tier.KERNEL).accepts(Tier.PROCESS)
