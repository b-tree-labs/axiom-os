# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A repository's GitHub settings, set to what RIVET needs and kept there.

Acceptance:
  GS-1 The differences are worked out from facts alone, each with its reason.
  GS-2 A merge method RIVET or a workflow uses is never switched off, whatever the config says.
  GS-3 Protection, rulesets and reviews are reported, never written.
  GS-4 Nothing is written without act; each write is logged with old and new value.
  GS-5 A repository can opt out, keep a value, or ask for another one.
  GS-6 No admin rights is said once and fails nothing.
  GS-7 A long-lived branch is not put at risk by automatic branch deletion.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest

from axiom.extensions.builtins.release import github_settings as G
from axiom.extensions.builtins.release import repo_align as R
from axiom.extensions.builtins.release import skills as release_skills
from axiom.extensions.builtins.release.lander.actor import merge_command
from axiom.infra.skills import SkillContext, SkillRegistry

OLD = {
    "allow_squash_merge": True, "allow_merge_commit": True, "allow_rebase_merge": True,
    "allow_auto_merge": False, "delete_branch_on_merge": False, "allow_update_branch": False,
    "squash_merge_commit_title": "COMMIT_OR_PR_TITLE", "squash_merge_commit_message": "COMMIT_MESSAGES",
}
CI = "on: [pull_request]\njobs:\n  test:\n    runs-on: x\n"


def checks(*names, strict=False, app=None):
    rows = [{"context": n, **({"integration_id": app} if app else {})} for n in names]
    return {"type": "required_status_checks", "ruleset_id": 1,
            "parameters": {"required_status_checks": rows, "strict_required_status_checks_policy": strict}}


def facts(**kw):
    base = {"name": "octo/widgets", "admin": True, "settings": dict(OLD), "workflows": {"ci.yml": CI},
            "rules": [checks("test")], "reported": frozenset({"test"})}
    return G.Facts(**{**base, **kw})


def wanted(**kw):
    return {c.setting: c.new for c in G.differences(facts(**kw))}


# ---- GS-1, GS-2


def test_gs1_todays_defaults():
    found = G.differences(facts())
    assert {c.setting: c.new for c in found} == {
        "allow_rebase_merge": False, "delete_branch_on_merge": True, "allow_update_branch": True,
        "squash_merge_commit_title": "PR_TITLE", "squash_merge_commit_message": "PR_BODY",
    }
    assert all(c.reason and c.old == OLD[c.setting] for c in found)


def test_gs1_a_repository_in_line_has_no_difference():
    good = {**OLD, **wanted()}
    assert G.differences(facts(settings=good)) == [] and G.findings(facts(settings=good)) == []


def test_gs2_the_methods_are_the_ones_the_code_really_uses():
    assert "--merge" in merge_command(1, "merge", "abc")
    remind = Path(__file__).resolve().parents[6] / "actions/rivet-land/scripts/rivet_remind.py"
    assert '"merge", str(number), "--repo", repo, "--squash"' in remind.read_text(encoding="utf-8")
    assert G.methods_in_use(facts()) == {"merge", "squash"}


def test_gs2_a_method_rivet_uses_is_switched_on_and_never_off():
    assert wanted(settings={**OLD, "allow_merge_commit": False})["allow_merge_commit"] is True
    told = facts(config="[github_settings]\nallow_merge_commit = false\n")
    assert "allow_merge_commit" not in {c.setting for c in G.differences(told)}
    assert any("allow_merge_commit" in t and "uses" in t for t in G.findings(told))


def test_gs2_a_method_a_workflow_uses_stays():
    flow = {"ci.yml": CI, "x.yml": "on: push\njobs:\n  a:\n    steps:\n      - run: |\n          gh pr merge 1 \\\n            --rebase\n"}
    assert "allow_rebase_merge" not in wanted(workflows=flow)


def test_gs2_with_a_merge_queue_the_methods_are_left_alone():
    off = {**OLD, "allow_merge_commit": False}
    assert not set(G._METHOD.values()) & wanted(settings=off, config='land_method = "enqueue"\n').keys()


def test_auto_merge_only_where_something_uses_it():
    assert "allow_auto_merge" not in wanted()
    assert "allow_auto_merge" not in wanted(settings={**OLD, "allow_auto_merge": True})
    assert wanted(config='land_method = "enqueue"\n')["allow_auto_merge"] is True
    assert wanted(config='[raci]\nauto_allowed = ["merge", "drift_repair"]\n')["allow_auto_merge"] is True
    flow = "on: push\njobs:\n  a:\n    steps:\n      - run: gh pr merge 1 --auto --squash\n"
    assert wanted(workflows={"x.yml": flow})["allow_auto_merge"] is True
    assert "allow_auto_merge" not in wanted(workflows={"x.yml": flow.replace("- run", "# run")})


# ---- GS-5


def test_gs5_opt_out_leave_and_override():
    off = facts(config="[github_settings]\nenabled = false\n", rules=[])
    assert G.differences(off) == [] and G.findings(off) == []
    kept = wanted(config='[github_settings]\nallow_update_branch = "leave"\nsquash_merge_commit_message = "BLANK"\n')
    assert "allow_update_branch" not in kept and kept["squash_merge_commit_message"] == "BLANK"


@pytest.mark.parametrize("text", ["not [toml", "[github_settings]\nallow_typo = true\n",
                                  '[github_settings]\ndelete_branch_on_merge = "yes"\n', "github_settings = 3\n",
                                  '[github_settings]\nenabled = "no"\n'])
def test_gs5_a_config_that_cannot_be_understood_changes_nothing(text):
    assert G.differences(facts(config=text)) == []
    assert any("release-lander.toml" in t for t in G.findings(facts(config=text)))


def test_the_repositorys_own_no_to_deleting_branches_is_kept():
    assert "delete_branch_on_merge" not in wanted(config="delete_head_on_land = false\n")


# ---- GS-3: the findings


def said(**kw):
    return " | ".join(G.findings(facts(**kw)))


def test_a_required_check_nothing_makes():
    assert "`old`" in said(rules=[checks("test", "old")])
    assert said(rules=[checks("test", "old")], reported=frozenset({"old"})) == ""
    assert said(rules=[checks("test", "old")], reported=None) == "", "not known is not gone"
    assert said(rules=[checks("old")], workflows={"ci.yml": "a: [b"}) == ""
    assert said(rules=[checks("old", app=99)], reported=frozenset()) == "", "another app's check, and no evidence"
    assert "`test`" in said(workflows={"ci.yml": CI.replace("[pull_request]", "[schedule]")}, reported=frozenset())


@pytest.mark.parametrize("job, name, made", [
    ("  t:\n    name: Unit (${{ matrix.py }})\n    strategy:\n      matrix:\n        py: ['3.12', '3.13']\n", "Unit (3.13)", True),
    ("  t:\n    name: Unit (${{ matrix.py }})\n    strategy:\n      matrix:\n        py: ['3.12', '3.13']\n", "Unit (3.10)", False),
    ("  t:\n    strategy:\n      matrix:\n        py: [3.12]\n        os: [a, b]\n", "t (3.12, b)", True),
    ("  t:\n    strategy:\n      matrix:\n        py: [3.12]\n", "t (3.11)", False),
    ("  t:\n    strategy:\n      matrix: ${{ fromJSON(needs.a.outputs.m) }}\n", "t (3.11)", True),
    ("  t:\n    strategy:\n      matrix:\n        include:\n          - py: 9\n", "t (9)", True),
    ("  t:\n    name: Call\n    uses: ./.github/workflows/x.yml\n", "Call / Lint", True),
    ("  t:\n    name: Call\n    uses: ./.github/workflows/x.yml\n", "Lint", False),
])
def test_the_names_a_workflow_makes(job, name, made):
    flow = {"ci.yml": "on:\n  pull_request:\njobs:\n" + job}
    assert (said(rules=[checks(name)], workflows=flow, reported=frozenset()) == "") is made


def test_the_same_rule_in_two_places():
    classic = {"required_status_checks": {"contexts": ["test"], "strict": False}}
    assert "both" in said(protection=classic)
    assert said(protection={"enforce_admins": {"enabled": True}}) == ""


def test_no_required_checks_only_when_that_was_read():
    assert "no required checks" in said(rules=[])
    assert said(rules=[], rules_read=False) == ""
    assert "no required checks" not in said(rules=[], admin=False), "GitHub hides protection from non-admins"


def test_a_review_rule_rivet_cannot_pass():
    rule = {"type": "pull_request", "ruleset_id": 7, "parameters": {"required_approving_review_count": 1}}
    both = [checks("test"), rule]
    assert "review" in said(rules=both, bypass={7: False})
    assert said(rules=both, bypass={7: True}) == ""
    assert "could not be read" in said(rules=both, bypass={7: None})
    none = {**rule, "parameters": {"required_approving_review_count": 0}}
    assert said(rules=[checks("test"), none]) == ""
    classic = {"required_pull_request_reviews": {"required_approving_review_count": 0, "require_code_owner_reviews": True}}
    assert "review" in said(protection=classic, bypass={"classic": False})


def test_rules_that_refuse_rivets_merge_method():
    assert "linear history" in said(rules=[checks("test"), {"type": "required_linear_history"}])
    rule = {"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}}
    assert "merge commit" in said(rules=[checks("test"), rule])


def test_strict_is_reported_and_is_not_a_difference():
    assert "up to date" in said(rules=[checks("test", strict=True)])
    assert "up to date" in said(rules=[], protection={"required_status_checks": {"contexts": ["test"], "strict": True}})
    assert "strict" not in wanted(rules=[checks("test", strict=True)])


def test_what_competes_with_rivet():
    assert ".mergify.yml" in said(files=(".mergify.yml", "README.md"))
    assert "`automerge`" in said(labels=("automerge", "bug"))
    assert "merge queue" in said(rules=[checks("test"), {"type": "merge_queue"}])
    assert "merge queue" not in said(rules=[checks("test"), {"type": "merge_queue"}], config='land_method = "enqueue"\n')
    flow = "on: push\njobs:\n  a:\n    steps:\n      - run: gh pr merge 1 --squash\n"
    assert "bot.yml" in said(workflows={"ci.yml": CI, "bot.yml": flow})
    assert said(workflows={"ci.yml": CI, "rivet-lander.yml": flow}) == ""


# ---- GS-7


def test_gs7_a_long_lived_branch_keeps_automatic_deletion_off():
    risky = {"long_lived": ("release/1.x",)}
    assert "delete_branch_on_merge" not in wanted(**risky) and "release/1.x" in said(**risky)
    assert "release/1.x" in said(settings={**OLD, "delete_branch_on_merge": True}, **risky)
    told = "[github_settings]\ndelete_branch_on_merge = true\n"
    assert wanted(config=told, **risky)["delete_branch_on_merge"] is True


@pytest.mark.parametrize("name, long", [("release/1.x", True), ("release-2.4.x", True), ("develop", True), ("staging", True),
                                        ("release/1.2.3", False), ("rivet-fix/3-abc", False), ("rivet-charts", False),
                                        ("feat/x", False), ("hotfix/one-thing", False)])
def test_gs7_which_names_are_long_lived(name, long):
    assert bool(G.LONG_LIVED.match(name)) is long


# ---- reading and writing


class Hub:
    """GitHub for one repository. Every write is kept."""

    def __init__(self, *, admin=True, config="", keep=(), refuse=False, heads=(), protection=None, rules=None, extra=None):
        self.admin, self.config, self.keep, self.refuse = admin, config, keep, refuse
        self.heads, self.protection = heads, protection
        self.rules = [checks("test")] if rules is None else rules
        self.settings, self.writes, self.extra = dict(OLD), [], extra or {}

    def repo(self):
        shown = self.settings if self.admin else {}
        return {"default_branch": "main", "permissions": {"admin": self.admin}, **shown}

    def __call__(self, args, body):
        line = " ".join(args)
        if line.startswith("api -X PATCH"):
            self.writes.append((args[-1], body))
            if self.refuse:
                raise R.Unread("HTTP 422")
            self.settings.update({k: v for k, v in body.items() if k not in self.keep})
            return json.dumps(self.repo())
        if "-X" in args:
            raise AssertionError(line)
        if line.startswith("api graphql"):
            return json.dumps({"data": {"repository": {
                "config": {"text": self.config}, "lander": {"text": "x"},
                "flows": {"entries": [{"name": "ci.yml", "object": {"text": CI}}]},
                "root": {"entries": [{"name": "README.md"}]}, "dotgithub": None, "labels": {"nodes": []},
                "pullRequests": {"nodes": [{"commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {
                    "totalCount": 1, "nodes": [{"name": "test"}]}}}}]}}]},
                "releases": {"nodes": list(self.heads)}, **self.extra}}})
        if line.endswith("/protection"):
            if self.protection is None:
                raise R.Unread("gh: Branch not protected (HTTP 404)")
            return json.dumps(self.protection)
        if "/rules/branches/main" in line:
            return json.dumps(self.rules)
        if "/rules/branches/" in line:
            return "[]"
        if re.fullmatch(r"api repos/[\w-]+/[\w-]+", line):
            return json.dumps(self.repo())
        raise R.Unread(f"HTTP 404 {line}")


def test_gs4_reading_writes_nothing_and_act_logs_old_and_new(tmp_path):
    hub = Hub()
    out = G.align(["octo/widgets"], tmp_path, run=hub)
    assert hub.writes == [] and not G.log_path(tmp_path).exists()
    assert "allow_rebase_merge: true -> false" in out["text"] and "--act" in out["text"]
    out = G.align(["octo/widgets"], tmp_path, run=hub, act=True)
    assert [w[0] for w in hub.writes] == ["repos/octo/widgets"], "one write, to the repository's own settings"
    rows = [json.loads(x) for x in G.log_path(tmp_path).read_text().splitlines()]
    assert {(r["setting"], r["old"], r["new"]) for r in rows} >= {("allow_rebase_merge", True, False)}
    assert all(r["repo"] == "octo/widgets" and r["at"] for r in rows) and len(rows) == 5
    assert "gh api -X PATCH repos/octo/widgets" in out["text"] and "-F allow_rebase_merge=true" in out["text"]
    G.align(["octo/widgets"], tmp_path, run=hub, act=True)
    assert len(hub.writes) == 1, "a second run has nothing to do"


def test_title_and_message_are_sent_together(tmp_path):
    hub = Hub(config='[github_settings]\nsquash_merge_commit_title = "leave"\n')
    G.align(["octo/widgets"], tmp_path, run=hub, act=True)
    assert hub.writes[0][1]["squash_merge_commit_title"] == "COMMIT_OR_PR_TITLE"


def test_undo_sends_title_and_message_together_too(tmp_path):
    hub = Hub()
    hub.settings["squash_merge_commit_title"] = "PR_TITLE"
    out = G.align(["octo/widgets"], tmp_path, run=hub, act=True)
    undo = next(line for line in out["text"].splitlines() if "undo:" in line)
    assert "squash_merge_commit_title=PR_TITLE" in undo and "squash_merge_commit_message=COMMIT_MESSAGES" in undo


def test_only_what_github_really_changed_is_logged(tmp_path):
    hub = Hub(keep=("allow_update_branch",))
    out = G.align(["octo/widgets"], tmp_path, run=hub, act=True)
    assert "allow_update_branch" not in G.log_path(tmp_path).read_text()
    assert "GitHub kept allow_update_branch" in out["text"]


def test_a_refused_write_is_said_and_the_run_goes_on(tmp_path):
    out = G.align(["octo/widgets", "octo/gears"], tmp_path, run=Hub(refuse=True), act=True)
    assert len(out["errors"]) == 2 and "HTTP 422" in out["text"]


def test_gs6_no_admin_rights_is_said_once(tmp_path):
    hub = Hub(admin=False)
    out = G.align(["octo/widgets", "octo/gears"], tmp_path, run=hub, act=True)
    assert hub.writes == [] and out["errors"] == []
    assert out["text"].count("admin") == 1 and "octo/widgets, octo/gears" in out["text"]


def test_gs7_a_long_lived_head_is_found_from_github(tmp_path):
    head = {"name": "release/1.x", "associatedPullRequests": {"totalCount": 2}, "branchProtectionRule": None}
    assert G.read("octo/widgets", Hub(heads=[head])).long_lived == ("release/1.x",)
    never = {**head, "associatedPullRequests": {"totalCount": 0}}
    safe = {**head, "branchProtectionRule": {"allowsDeletions": False}}
    assert G.read("octo/widgets", Hub(heads=[never])).long_lived == ()
    assert G.read("octo/widgets", Hub(heads=[safe])).long_lived == ()


def skill(tmp_path, **params):
    registry = SkillRegistry()
    release_skills.bind(registry)
    ctx = SkillContext(registry=registry, state_dir=tmp_path, logger=logging.getLogger("t"), user_prompt=None)
    return release_skills.github_settings(params, ctx)


def test_the_verb(tmp_path):
    hub = Hub()
    assert skill(tmp_path, repo="octo/widgets", _gh=hub).ok and hub.writes == []
    assert skill(tmp_path, repo="octo/widgets", act=True, _gh=hub).ok and len(hub.writes) == 1
    assert not skill(tmp_path, repo="widgets", _gh=hub).ok
    assert not skill(tmp_path, _gh=hub).ok, "no repository named, and this node is not armed"
