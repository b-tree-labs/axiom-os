# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The action's retry wrapper accepts every argument the lander's effects pass.

Allowing ``ci_start`` in a repository's lander config made every run crash:
``_Backoff._run() got an unexpected keyword argument 'token_env'``. The wrapper
overrode ``GitEffects._run`` with a narrower signature, so the CI-start path's
close and reopen, which pass the token to use, crashed the whole pass.
"""

from __future__ import annotations

import sys
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import rivet_remind  # noqa: E402
from axiom.extensions.builtins.release.lander import actor  # noqa: E402


class _Lander:
    token_env = "GH_TOKEN"
    approval_ttl_hours = 72


def _effects(monkeypatch, tmp_path):
    """The effects object ``_act`` hands to the actor, built without running a pass."""
    captured = {}

    def fake_run_actor(loaded, **kwargs):
        captured["effects"] = kwargs["effects"]
        return None

    monkeypatch.setattr(actor, "run_actor", fake_run_actor)
    rivet_remind._act(client=None, repo="example-org/app", loaded=[object()], lander=_Lander(), state_dir=tmp_path)
    return captured["effects"]


def test_the_ci_start_token_reaches_the_forge_call(monkeypatch, tmp_path):
    calls = []

    def fake_run(self, args, *, token_env=""):
        calls.append((list(args), token_env))
        return "ok"

    monkeypatch.setattr(actor.GitEffects, "_run", fake_run)
    effects = _effects(monkeypatch, tmp_path)
    assert effects._run(["gh", "pr", "close", "7"], token_env="RIVET_CI_START_TOKEN") == "ok"
    assert calls == [(["gh", "pr", "close", "7"], "RIVET_CI_START_TOKEN")]


def test_a_call_without_the_keyword_still_works(monkeypatch, tmp_path):
    calls = []

    def fake_run(self, args, *, token_env=""):
        calls.append(token_env)
        return "ok"

    monkeypatch.setattr(actor.GitEffects, "_run", fake_run)
    assert _effects(monkeypatch, tmp_path)._run(["gh", "pr", "view", "7"]) == "ok"
    assert calls == [""]
