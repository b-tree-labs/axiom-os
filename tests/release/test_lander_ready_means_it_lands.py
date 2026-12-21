# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A pull request the lander calls "Ready" is one the lander lands (2026-11-27).

Recorded data, read with ``gh`` on 2026-11-27 (read only), a tier-2 docs pull request whose
required checks were green and which carried the comment "Ready: RIVET merges this on its next
pass. What to do: Nothing." for hours while the ``land --act`` step reported ``verified`` with
reason ``unknown`` and merged nothing:

* ``data/pr_view_2505_green_ready.json``: ``gh pr view 2505 --json
  headRefOid,baseRefName,isDraft,statusCheckRollup,labels`` (links dropped).
* ``data/ready_timeline_2505.json``: the GraphQL answer to the ready-for-review timeline query.

Cause: the lander's own guard against force pushes refused any argument equal to ``-f``. For
``gh api graphql`` that flag is a field, not a force, so the ready-time read was refused,
the evidence was "unreadable", and the check state came back ``unknown``.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from axiom.extensions.builtins.release.lander import actor as actor_mod
from axiom.extensions.builtins.release.lander.actor import GitEffects, _land_pinned
from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused

DATA = Path(__file__).parent / "data"
SHA = json.loads((DATA / "pr_view_2505_green_ready.json").read_text())["headRefOid"]


class _Gh:
    """Stands in for the ``gh`` binary with the recorded answers. Records every call."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args, **_kw):
        self.calls.append(list(args))
        out = ""
        if args[:3] == ["gh", "pr", "view"]:
            out = (DATA / "pr_view_2505_green_ready.json").read_text()
        elif args[:3] == ["gh", "api", "graphql"]:
            out = (DATA / "ready_timeline_2505.json").read_text()
        elif args[:2] == ["gh", "api"] and "protection" in args[2]:
            out = json.dumps(
                {"required_status_checks": {"contexts": ["Guards", "Lint", "Unit Tests (3.13)"]}}
            )
        elif args[:2] == ["gh", "api"]:
            out = "[]"
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")


@pytest.fixture()
def gh(monkeypatch):
    fake = _Gh()
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


def _effects() -> GitEffects:
    return GitEffects(repo="owner/repo", token_env="GH_TOKEN")


def test_a_graphql_field_flag_is_not_a_force_push(gh):
    ready, known = _effects()._ready_at(2505)
    assert known is True
    assert ready is not None


def test_green_required_checks_on_a_ready_pull_request_read_as_passing(gh):
    assert _effects().rerun(2505, SHA) == "passing"


def test_the_pass_lands_what_the_comment_called_ready(gh):
    done = []
    action = SimpleNamespace(action_id="a1", complete=lambda payload: done.append(payload))
    steps: list[str] = []
    outcome = _land_pinned(
        effects=_effects(), action=action, number=2505, sha=SHA, method="merge", steps=steps
    )
    assert outcome.status == "landed", outcome.reason
    merges = [c for c in gh.calls if c[:3] == ["gh", "pr", "merge"]]
    assert len(merges) == 1
    assert merges[0][-2:] == ["--match-head-commit", SHA]


def test_a_check_state_nobody_could_read_is_said_in_words(monkeypatch):
    effects = _effects()
    monkeypatch.setattr(effects, "rerun", lambda number, sha: "unknown")
    action = SimpleNamespace(action_id="a1", complete=lambda payload: None)
    outcome = _land_pinned(
        effects=effects, action=action, number=1, sha="abc", method="merge", steps=[]
    )
    assert outcome.status == "verified"
    assert outcome.reason != "unknown"
    assert "not merged" in outcome.reason or "did not merge" in outcome.reason


@pytest.mark.parametrize(
    "args",
    [
        ["git", "push", "--force", "origin", "x"],
        ["git", "push", "-f", "origin", "x"],
        ["git", "push", "--force-with-lease", "origin", "x"],
        ["git", "push", "origin", "+x:y"],
    ],
)
def test_real_force_pushes_are_still_refused(args):
    with pytest.raises(LanderRefused):
        actor_mod._refuse_force(args)


def test_gh_field_flags_are_allowed():
    actor_mod._refuse_force(["gh", "api", "graphql", "-f", "query=q", "-F", "number=1"])
