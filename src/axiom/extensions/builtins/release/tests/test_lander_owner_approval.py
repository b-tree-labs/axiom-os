# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""#2927: a protected pull request its owner approved in a comment lands with no hand merge."""

from __future__ import annotations

import inspect
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from axiom.extensions.builtins.release.lander import owner_approval, skill
from axiom.extensions.builtins.release.lander.actor import landing_block
from axiom.extensions.builtins.release.lander.config import parse_config
from axiom.extensions.builtins.release.lander.model import pull_from_mapping

ROOT = Path(__file__).resolve().parents[6]
CONFIG = parse_config('''
human_paths_mode = "replace"
[raci]
approvers = ["@octo-owner:github"]
auto_allowed = ["merge"]
[human_paths]
security = ['(^|/)auth(/|$)']
''')


def pull(number=7, files=("src/auth/login.py",), checks="passing", **more):
    return replace(
        pull_from_mapping({
            "number": number, "title": "t", "head_ref": "feat/x", "head_sha": "c" * 40, "files": list(files),
            "checks": checks, "created_at": "2026-12-28T09:00:00Z", "updated_at": "2026-12-28T10:00:00Z",
        }),
        mergeable=True, checks=checks, **more,
    )


def forge(*, comments=(), labels=(), events=(), commits=(("2026-12-28T10:00:00Z", "feat: x"),)):
    asked = []

    def run(args):
        asked.append(args)
        if args[0] == "api":
            return "\n".join(json.dumps(event) for event in events)
        return json.dumps({
            "labels": [{"name": name} for name in labels],
            "comments": [{"author": {"login": who}, "body": body, "createdAt": at} for who, body, at in comments],
            "commits": [{"oid": "c" * 40, "committedDate": at, "messageHeadline": line} for at, line in commits],
        })

    run.asked = asked
    return run


LATER = "2026-12-28T11:00:00Z"
YES = ("octo-owner", "Approved: rehearse before release", LATER)


def held(run, item=None):
    return landing_block(owner_approval.clear([item or pull()], CONFIG, "o/r", run)[0], CONFIG)


def test_the_owners_comment_lifts_the_hold():
    assert held(forge()) == "protected:security"
    assert held(forge(comments=[YES])) == ""
    assert held(forge(comments=[("octo-owner", "/rivet approve looks right", LATER)])) == ""


@pytest.mark.parametrize("run", [
    forge(comments=[("someone-else", "Approved: me too", LATER)]),
    forge(comments=[("octo-owner", "Approved:", LATER)]),
    forge(comments=[("octo-owner", "Not yet. Approved: later", LATER)]),
    forge(comments=[YES], commits=(("2026-12-28T12:00:00Z", "feat: one more thing"),)),
    forge(labels=["approved-by-owner"], events=[{
        "event": "labeled", "label": {"name": "approved-by-owner"}, "actor": {"login": "someone-else"}, "created_at": LATER}]),
])
def test_what_is_not_the_owners_yes_to_these_commits_leaves_the_hold(run):
    assert held(run) == "protected:security"


def test_merging_the_base_in_does_not_undo_an_approval():
    commits = (("2026-12-28T12:00:00Z", "Merge branch 'main' into feat/x"),)
    assert held(forge(comments=[YES], commits=commits)) == ""


def test_the_owners_label_counts_too():
    event = {"event": "labeled", "label": {"name": "approved-by-owner"}, "actor": {"login": "octo-owner"}, "created_at": LATER}
    assert held(forge(labels=["approved-by-owner"], events=[event])) == ""


def test_an_approval_that_cannot_be_read_leaves_the_hold():
    def broken(args):
        raise RuntimeError("HTTP 502")

    assert held(broken) == "protected:security"


def test_an_approval_lifts_only_the_protected_hold():
    run = forge(comments=[YES])
    assert held(run, pull(checks="failing")) == "checks not green"
    assert "ada" in held(run, pull(pending_human_reviewers=("ada",)))


def test_an_unprotected_pull_request_and_a_draft_cost_no_read():
    run = forge(comments=[YES])
    pulls = [pull(files=("src/x.py",)), pull(8, draft=True)]
    assert owner_approval.clear(pulls, CONFIG, "o/r", run) == pulls
    assert run.asked == []


def test_both_the_report_and_the_landing_pass_read_approvals():
    assert inspect.getsource(skill).count("owner_approval.clear(forge.list_open(repo), config, repo)") == 2


def test_the_rules_are_the_shared_actions():
    sys.path.insert(0, str(ROOT / "actions" / "rivet-land" / "scripts"))
    try:
        import rivet_approval as shared
    finally:
        sys.path.pop(0)
    for name in ("Approval", "with_relay", "is_approval_comment", "approval"):
        assert inspect.getsource(getattr(owner_approval, name)) == inspect.getsource(getattr(shared, name)), name
    assert owner_approval._COMMENT == shared._COMMENT
    assert owner_approval._BASE_MERGE == shared._BASE_MERGE


def test_an_approval_comment_starts_a_landing_pass_and_other_comments_start_nothing():
    text = (ROOT / ".github" / "workflows" / "rivet-lander.yml").read_text(encoding="utf-8")
    condition = " ".join(yaml.safe_load(text)["jobs"]["land"]["if"].split())
    assert "github.event_name != 'issue_comment' ||" in condition
    assert "startsWith(github.event.comment.body, 'Approved:')" in condition
