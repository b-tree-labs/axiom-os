# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""RIVET deletes a pull request's head branch when it lands it, and only when that is safe.

Nothing deleted the head branch of a landed pull request, so a busy repository kept
more than a thousand. The lander now deletes it right after the merge, unless an open
pull request is stacked on it (deleting a base closes those), the branch moved past the
commit that landed (a late commit is work), it lives in a fork, or it is the default or
a protected branch. A failure here never fails the landing.
"""

from __future__ import annotations

import json

import pytest

from axiom.extensions.builtins.release.lander import head_cleanup as hc
from axiom.extensions.builtins.release.lander.actor import GitEffects
from axiom.extensions.builtins.release.lander.config import parse_config
from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused

SHA = "a" * 40
REPO = "owner/repo"


class FakeGh:
    def __init__(self, *, state="MERGED", head="feat/x", cross=False, base="main",
                 tip=SHA, stacked=(), default="main", fail=()):  # fmt: skip
        self.pr = {"state": state, "headRefName": head, "isCrossRepository": cross,
                   "baseRefName": base}  # fmt: skip
        self.tip, self.stacked, self.default, self.fail = tip, stacked, default, set(fail)
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        joined = " ".join(args)
        for key in self.fail:
            if key in joined:
                raise LanderRefused(f"{key} failed")
        if args[:3] == ["gh", "pr", "view"]:
            return json.dumps(self.pr)
        if args[:3] == ["gh", "pr", "list"]:
            return json.dumps([{"number": n} for n in self.stacked])
        if "git/ref/heads/" in joined:
            return json.dumps({"object": {"sha": self.tip}})
        if args[:3] == ["gh", "repo", "view"]:
            return json.dumps({"defaultBranchRef": {"name": self.default}})
        if "-X" in args and "DELETE" in args:
            return ""
        raise AssertionError(f"unexpected call {args}")

    @property
    def deleted(self) -> list[str]:
        return [a[-1] for a in self.calls if "DELETE" in a]


def test_a_landed_head_branch_is_deleted_through_the_api():
    gh = FakeGh()
    done = hc.tidy_head(REPO, 7, SHA, gh)
    assert done.deleted and gh.deleted == [f"repos/{REPO}/git/refs/heads/feat/x"]
    assert "git push" not in " ".join(" ".join(c) for c in gh.calls)


def test_a_branch_another_open_pull_request_is_stacked_on_is_kept():
    gh = FakeGh(stacked=[9])
    done = hc.tidy_head(REPO, 7, SHA, gh)
    assert not done.deleted and gh.deleted == [] and "#9" in done.note


def test_a_branch_that_moved_past_the_landed_commit_is_kept():
    gh = FakeGh(tip="b" * 40)
    done = hc.tidy_head(REPO, 7, SHA, gh)
    assert not done.deleted and gh.deleted == [] and "moved" in done.note


@pytest.mark.parametrize(
    "kw, why",
    [
        ({"cross": True}, "fork"),
        ({"head": "stable", "default": "stable"}, "default"),
        ({"head": "release/1.2"}, "protected"),
        ({"state": "OPEN"}, "not merged"),
    ],
)
def test_forks_default_protected_and_unmerged_heads_are_kept(kw, why):
    gh = FakeGh(**kw)
    done = hc.tidy_head(REPO, 7, SHA, gh)
    assert not done.deleted and gh.deleted == [] and why in done.note


def test_an_error_anywhere_is_a_note_never_an_exception():
    for step in ("pr view", "pr list", "git/ref/heads", "DELETE"):
        done = hc.tidy_head(REPO, 7, SHA, FakeGh(fail=[step]))
        assert not done.deleted and done.note


def test_the_lander_deletes_after_a_merge_and_not_after_an_enqueue(monkeypatch):
    seen = []
    monkeypatch.setattr(
        hc, "tidy_head", lambda repo, n, sha, run: seen.append((n, sha)) or hc.Cleanup(True, "")
    )
    fx = GitEffects(repo=REPO, token_env="T", delete_head=True)
    monkeypatch.setattr(fx, "_run", lambda args, **kw: "")
    fx.land(7, SHA, "merge")
    fx.land(8, SHA, "enqueue")
    assert seen == [(7, SHA)]
    off = GitEffects(repo=REPO, token_env="T", delete_head=False)
    monkeypatch.setattr(off, "_run", lambda args, **kw: "")
    off.land(9, SHA, "merge")
    assert seen == [(7, SHA)]


def test_a_failed_cleanup_does_not_fail_the_landing(monkeypatch):
    def boom(*a):
        raise RuntimeError("network")

    monkeypatch.setattr(hc, "tidy_head", boom)
    fx = GitEffects(repo=REPO, token_env="T", delete_head=True)
    monkeypatch.setattr(fx, "_run", lambda args, **kw: "")
    fx.land(7, SHA, "merge")  # does not raise


def test_the_setting_defaults_on_and_can_be_turned_off():
    assert parse_config("").delete_head_on_land is True
    assert parse_config("delete_head_on_land = false").delete_head_on_land is False
    with pytest.raises(LanderRefused):
        parse_config('delete_head_on_land = "yes"')


def test_a_branch_github_already_deleted_is_said_so():
    class Gone(FakeGh):
        def __call__(self, args):
            if "git/ref/heads/" in " ".join(args):
                raise LanderRefused("gh: Not Found (HTTP 404)")
            return super().__call__(args)

    gh = Gone()
    done = hc.tidy_head(REPO, 7, SHA, gh)
    assert not done.deleted and gh.deleted == [] and "already gone" in done.note
