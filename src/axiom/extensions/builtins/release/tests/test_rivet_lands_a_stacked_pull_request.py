# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""RIVET lands the bottom of a stack through GitHub's asynchronous merge, and nothing above it.

GitHub refuses ``gh pr merge`` for a pull request another one is based on ("part of a stack
and must be merged using the asynchronous merge REST API"), so a green bottom of a stack was
never landed. The lander now falls back to ``merge-async`` for that refusal only, pinned to
the head that passed CI, and waits for the result. It does so only when the pull request's
base is the default branch: ``merge-async`` merges every pull request below the one named,
and none of those passed through the lander.
"""

from __future__ import annotations

import json

import pytest

from axiom.extensions.builtins.release.lander import head_cleanup as hc
from axiom.extensions.builtins.release.lander import stacked_merge as sm
from axiom.extensions.builtins.release.lander.actor import GitEffects
from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused

SHA = "a" * 40
REPO = "owner/repo"
REFUSAL = (
    "GraphQL: This pull request is part of a stack and must be merged using the asynchronous "
    "merge REST API. For more information, see https://docs.github.com/rest/pulls/pulls"
    "#merge-a-pull-request-asynchronously (mergePullRequest)"
)


class FakeGh:
    """``gh`` as GitHub answers for a pull request in a stack."""

    def __init__(self, *, base="main", default="main", head=SHA, replies=None, merge_ok=False):
        self.pr = {"baseRefName": base, "headRefOid": head}
        self.default, self.merge_ok = default, merge_ok
        # what PUT merge-async answers, then each GET of the request in turn
        self.replies = list(replies or [{"status": "merged", "details": {"message": "ok"}}])
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **_kw) -> str:
        self.calls.append(args)
        if args[:3] == ["gh", "pr", "merge"]:
            if self.merge_ok:
                return ""
            raise LanderRefused(REFUSAL)
        if args[:3] == ["gh", "pr", "view"]:
            return json.dumps(self.pr)
        if args[:3] == ["gh", "repo", "view"]:
            return json.dumps({"defaultBranchRef": {"name": self.default}})
        if args[:2] == ["gh", "api"] and "merge-async" in " ".join(args):
            return json.dumps(self.replies.pop(0))
        raise AssertionError(f"unexpected call {args}")

    def put(self) -> list[str]:
        (call,) = [a for a in self.calls if "PUT" in a]
        return call


def test_the_refusal_github_gives_for_a_stack_is_recognized():
    assert sm.is_stack_refusal(REFUSAL)
    assert not sm.is_stack_refusal("GraphQL: Pull request is not mergeable")
    assert not sm.is_stack_refusal("Head branch was modified. Review and try the merge again.")


def test_the_bottom_of_a_stack_is_merged_asynchronously_at_the_head_that_passed_ci():
    gh = FakeGh()
    assert sm.merge_async(REPO, 557, SHA, gh) == "merged"
    put = gh.put()
    assert put[:5] == ["gh", "api", "-X", "PUT", f"repos/{REPO}/pulls/557/merge-async"]
    assert f"sha={SHA}" in put and "merge_method=merge" in put
    assert "merge_action=direct_merge" in put  # never into a merge queue by surprise


def test_a_pending_merge_is_followed_until_it_ends():
    uuid = "1b4e28ba-2fa1-11d2-883f-0016d3cca427"
    pending = {"status": "pending", "details": {"uuid": uuid, "message": "queued"}}
    gh = FakeGh(replies=[pending, pending, {"status": "merged", "details": {"message": "done"}}])
    slept = []
    assert sm.merge_async(REPO, 557, SHA, gh, sleep=slept.append) == "merged"
    gets = [a for a in gh.calls if a[:2] == ["gh", "api"] and "PUT" not in a]
    assert [a[-1] for a in gets] == [f"repos/{REPO}/pulls/557/merge-async/{uuid}"] * 2
    assert slept == [sm.EVERY_S, sm.EVERY_S]


def test_a_failed_or_unfinished_merge_is_refused_and_says_why():
    failed = {"status": "failed", "details": {"message": "Head branch was modified"}}
    with pytest.raises(LanderRefused, match="ended failed: Head branch was modified"):
        sm.merge_async(REPO, 557, SHA, FakeGh(replies=[failed]))
    pending = {"status": "pending", "details": {"uuid": "u", "message": "queued"}}
    times = iter([0.0, 0.0, 400.0])
    with pytest.raises(LanderRefused, match="still pending"):
        sm.merge_async(
            REPO, 557, SHA, FakeGh(replies=[pending, pending]),
            sleep=lambda s: None, clock=lambda: next(times),
        )  # fmt: skip


def test_a_pull_request_stacked_on_another_is_not_merged_with_the_ones_below_it():
    gh = FakeGh(base="feat/parent")
    with pytest.raises(LanderRefused, match="stacked on feat/parent"):
        sm.merge_async(REPO, 558, SHA, gh)
    assert not [a for a in gh.calls if "PUT" in a]


def test_a_pull_request_that_moved_past_the_head_that_passed_ci_is_not_merged():
    gh = FakeGh(head="b" * 40)
    with pytest.raises(LanderRefused, match="moved past"):
        sm.merge_async(REPO, 557, SHA, gh)
    assert not [a for a in gh.calls if "PUT" in a]


def test_the_lander_falls_back_for_a_stack_and_then_tidies_the_head(monkeypatch):
    cleaned = []
    monkeypatch.setattr(
        hc, "tidy_head", lambda repo, n, sha, run: cleaned.append(n) or hc.Cleanup(False, "")
    )
    fx = GitEffects(repo=REPO, token_env="T", delete_head=True)
    gh = FakeGh()
    monkeypatch.setattr(fx, "_run", gh)
    fx.land(557, SHA, "merge")
    assert [a[:3] for a in gh.calls][0] == ["gh", "pr", "merge"]
    assert gh.put() and cleaned == [557]


def test_the_lander_does_not_fall_back_for_anything_else(monkeypatch):
    fx = GitEffects(repo=REPO, token_env="T", delete_head=False)

    def not_mergeable(args, **_kw):
        raise LanderRefused("GraphQL: Pull request is not mergeable")

    monkeypatch.setattr(fx, "_run", not_mergeable)
    with pytest.raises(LanderRefused, match="not mergeable"):
        fx.land(7, SHA, "merge")
    gh = FakeGh()  # an enqueue keeps its own path, refusal and all
    monkeypatch.setattr(fx, "_run", gh)
    with pytest.raises(LanderRefused, match="part of a stack"):
        fx.land(7, SHA, "enqueue")
    assert not [a for a in gh.calls if "PUT" in a]


def test_an_ordinary_pull_request_still_lands_the_ordinary_way(monkeypatch):
    fx = GitEffects(repo=REPO, token_env="T", delete_head=False)
    gh = FakeGh(merge_ok=True)
    monkeypatch.setattr(fx, "_run", gh)
    fx.land(7, SHA, "merge")
    assert gh.calls == [["gh", "pr", "merge", "7", "--merge", "--match-head-commit", SHA]]
