# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A release command that crashes says why. It used to exit 1 with no output at all."""

from __future__ import annotations

from axiom.extensions.builtins.release import cli
from axiom.infra import skill_dispatch
from axiom.infra.skills import SkillResult

CRASH = ["ModuleNotFoundError: No module named 'yaml'", "Skill release.land failed unexpectedly. Re-run with AXIOM_DEBUG=1"]


def _land(monkeypatch, errors):
    result = SkillResult(ok=False, value=None, errors=errors)
    monkeypatch.setattr(skill_dispatch, "invoke_capability", lambda *a, **k: result)
    return cli.main(["land", "--repo", "o/r"])


def test_a_crash_is_printed(monkeypatch, capsys):
    assert _land(monkeypatch, CRASH) != 0
    assert "No module named 'yaml'" in capsys.readouterr().err


def test_a_refusal_the_skill_already_printed_is_not_repeated(monkeypatch, capsys):
    assert _land(monkeypatch, ["the forge refused"]) != 0
    assert capsys.readouterr().err == ""
