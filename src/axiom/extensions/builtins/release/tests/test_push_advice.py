# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Before a push, any harness can ask RIVET whether to (#2402).

Acceptance:
  PA-1 Wait when a push would waste a run or reach nobody; push when it is the next step.
  PA-2 GitHub away: unknown and the rules, never a guess.
  PA-3 The rules are the ones AGENTS.md carries.
  PA-4 Every read tool RIVET offers over MCP says when to use it, and answers with something.
  PA-5 The server names the tool inside what every host shows.
  PA-6 The budget is read as the landing action reads it.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.release import push_advice as P
from axiom.extensions.builtins.release import repo_align
from axiom.extensions.builtins.release import skills as release_skills
from axiom.infra.skills import SkillContext, SkillRegistry

NOW = datetime(2026, 12, 28, 20, 0, tzinfo=UTC)


def rollup(**checks):
    rows = [{"name": n, "status": "IN_PROGRESS" if c is None else "COMPLETED", "conclusion": c,
             "startedAt": "2026-12-28T19:50:00Z"} for n, c in checks.items()]
    return {"committedDate": "2026-12-28T19:48:00Z", "statusCheckRollup": {"contexts": {"nodes": rows}}}


def repo(pull=None, *, main=None, spent=None, batch=None, lander=True, **files):
    issues = [] if spent is None else [{
        "author": {"login": "github-actions"}, "updatedAt": "2026-12-28T13:00:00Z",
        "body": f"<!-- ci-budget month=2026-12 band=90 -->\nspend is **${spent:.2f}** of a **$700.00** budget"}]
    queue = [] if batch is None else [{"target": {
        "message": "test\n\nRivet-Batch: " + json.dumps({"base": "x", "members": [[n, "s"] for n in batch]})}}]
    return {"defaultBranchRef": {"name": "main", "target": main or rollup(Unit="SUCCESS")},
            "pullRequests": {"nodes": [pull] if pull else []}, "issues": {"nodes": issues},
            "queue": {"nodes": queue}, "lander": {"oid": "1"} if lander else None, **files}


def pull(*, state="OPEN", draft=False, mergeable="MERGEABLE", labels=(), **checks):
    return {"number": 7, "url": "https://x/7", "state": state, "isDraft": draft, "mergeable": mergeable,
            "labels": {"nodes": [{"name": n} for n in labels]}, "commits": {"nodes": [{"commit": rollup(**checks)}]}}


@pytest.mark.parametrize(("found", "want", "says"), [
    (repo(), "push", "no pull request"),
    (repo(pull(state="MERGED")), "wait", "already landed"),
    (repo(pull(state="CLOSED")), "wait", "closed without landing"),
    (repo(pull(Unit="SUCCESS"), batch=[5, 7]), "wait", "testing #5, #7 together"),
    (repo(pull(Unit="SUCCESS"), batch=[5, 6]), "wait", "ready and its checks pass"),
    (repo(pull(Unit=None, Lint="SUCCESS")), "wait", "1 checks are still running on the last push, from a commit 12 minutes old"),
    (repo(pull(Unit="FAILURE", Lint=None)), "push", "failed on the last push: Unit"),
    (repo(pull(Unit="FAILURE"), main=rollup(Unit="FAILURE")), "wait", "also fails on main"),
    (repo(pull(Unit="FAILURE", Lint="FAILURE"), main=rollup(Unit="FAILURE")), "push", "Lint, Unit"),
    (repo(pull(mergeable="CONFLICTING", Unit="SUCCESS")), "push", "conflicts with main"),
    (repo(pull(draft=True, Unit="SKIPPED")), "push", "a draft with nothing running"),
    (repo(pull()), "wait", "no check has reported"),
    (repo(pull(draft=True), spent=640), "push", "$640 of this month's $700"),
    (repo(pull(draft=True), spent=690), "wait", "$690 of this month's $700"),
    (repo(pull(draft=True, labels=["Urgent"]), spent=690), "push", "$690"),
])
def test_pa1_what_it_says(found, want, says):
    out = P.advise(found, "feat/x", now=NOW)
    assert out["advice"] == want and says in "; ".join(out["why"]), out
    assert out["next"] or want == "wait"


def test_pa1_the_default_branch_is_never_pushed():
    assert P.advise(repo(pull()), "main", now=NOW)["advice"] == "wait"


def test_pa1_a_rerun_replaces_the_failure_and_rivets_own_checks_do_not_count():
    commit = rollup(Unit="FAILURE", RIVET="FAILURE")
    commit["statusCheckRollup"]["contexts"]["nodes"] += [
        {"name": "Unit", "status": "COMPLETED", "conclusion": "SUCCESS", "startedAt": "2026-12-28T19:55:00Z"}, {}]
    row = pull()
    row["commits"]["nodes"][0]["commit"] = commit
    assert "its checks pass" in P.advise(repo(row), "b", now=NOW)["why"][0]


def test_the_local_check_it_names_is_one_the_repository_has():
    assert "push_check.py" in P.advise(repo(push_check={"oid": "1"}, pre_commit={"oid": "1"}), "b", now=NOW)["next"][0]
    assert "pre-commit run" in P.advise(repo(pre_commit={"oid": "1"}), "b", now=NOW)["next"][0]
    assert "AGENTS.md" in P.advise(repo(), "b", now=NOW)["next"][0]


def test_pa2_github_away_is_unknown_and_the_rules():
    def away(args, body):
        raise P.Unread("HTTP 502")

    for run in (away, lambda *_: "not json", lambda *_: '{"data": {"repository": null}}', lambda *_: "[]"):
        out = P.push_advice("a/b", "x", run=run, now=NOW)
        assert out["advice"] == "unknown" and out["rules"] == list(repo_align.RULES)


def test_pa3_one_source_for_the_rules():
    assert all(f"- {rule}\n" in repo_align.BLOCK for rule in repo_align.RULES)
    assert P.advise(repo(), "b", now=NOW)["rules"] == list(repo_align.RULES)
    assert not any("RIVET" in rule for rule in P.advise(repo(lander=False), "b", now=NOW)["rules"])


@pytest.fixture
def registry():
    found = SkillRegistry()
    release_skills.bind(found)
    return found


def test_pa4_every_mcp_read_says_what_it_is_for(registry):
    vague = [v for v in release_skills._MCP_READS if len(registry.spec(f"release.{v}").description) < 40]
    assert vague == []


def test_pa4_a_tool_that_prints_also_answers(registry, tmp_path, monkeypatch, capsys):
    ctx = SkillContext(registry=registry, state_dir=tmp_path, logger=logging.getLogger("t"), user_prompt=None)

    def legacy(args):
        print("two milestones")
        return 0

    out = release_skills._wrap_int_handler(legacy, keep=True)({}, ctx)
    assert out.ok and out.value == {"text": "two milestones"}
    assert capsys.readouterr().out == "two milestones\n", "the command line still prints it"


def test_pa4_the_skill_needs_a_repository_and_a_branch(registry, tmp_path):
    ctx = SkillContext(registry=registry, state_dir=tmp_path, logger=logging.getLogger("t"), user_prompt=None)
    assert not release_skills.push_advice({"repo": "a/b"}, ctx).ok
    assert not release_skills.push_advice({"repo": "b", "branch": "x"}, ctx).ok


def test_pa5_every_host_sees_the_tool_named():
    from axiom.extensions.builtins.mcp.server import SERVER_INSTRUCTIONS

    assert "axiom_release__push_advice" in SERVER_INSTRUCTIONS[:2048]


def test_pa6_the_budget_is_read_as_the_landing_action_reads_it():
    scripts = Path(__file__).resolve().parents[6] / "actions" / "rivet-land" / "scripts"
    if not (scripts / "rivet_budget.py").exists():
        pytest.skip("the action is not beside this checkout")
    sys.path.insert(0, str(scripts))
    try:
        import rivet_budget
    finally:
        sys.path.remove(str(scripts))
    for spent in (100, 559, 561, 600, 654.3, 678, 680, 700):
        for day in (2, 15, 28, 31):
            for month in ("2026-12", "2026-11"):
                for old in (1, 40):
                    now = NOW.replace(day=day)
                    body = f"<!-- ci-budget month={month} band=9 -->\n**${spent:,.2f}** of a **$700.00** budget"
                    stamp = (now - timedelta(hours=old)).isoformat()
                    theirs = rivet_budget.judge([{"by": "github-actions[bot]", "updated": stamp, "body": body}],
                                                now=now, warn_pct=80, stop_pct=97)
                    ours = P.budget([{"author": {"login": "github-actions"}, "updatedAt": stamp, "body": body}], now=now)
                    assert ours == (theirs.state, theirs.text), (spent, day, month, old)
