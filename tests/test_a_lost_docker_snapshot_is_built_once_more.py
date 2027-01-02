# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The federation harness builds again after Docker's snapshot race, once, and after nothing else."""

from __future__ import annotations

import pytest

from tests.federation_lifecycle.harness import FederationHarness, HarnessError

RACE = 'failed to solve: failed to prepare extraction snapshot "extract-1": parent snapshot sha256:ab: not found'


def _start(monkeypatch, errors: list[str]) -> int:
    builds: list[tuple[str, ...]] = []

    def compose(self, *args, **kwargs):
        builds.append(args)
        if errors:
            raise HarnessError(errors.pop(0))

    monkeypatch.setattr(FederationHarness, "_compose", compose)
    monkeypatch.setattr(FederationHarness, "_seed_keys", lambda self: None)
    monkeypatch.setattr(FederationHarness, "_wait_for_sshd", lambda self: None)
    try:
        FederationHarness().start()
    finally:
        _start.builds = len(builds)
    return len(builds)


def test_the_snapshot_race_gets_one_more_build(monkeypatch):
    assert _start(monkeypatch, [RACE]) == 2


@pytest.mark.parametrize(("errors", "builds"), [([RACE, RACE], 2), (["pip install failed"], 1)])
def test_a_second_race_and_any_other_error_still_fail(monkeypatch, errors, builds):
    with pytest.raises(HarnessError):
        _start(monkeypatch, errors)
    assert _start.builds == builds
