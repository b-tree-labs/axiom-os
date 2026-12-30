# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""New repositories, and agent instructions that fell behind (#2463).

Acceptance:
  RA-1 Text outside the markers is kept byte for byte; a second pass changes nothing.
  RA-2 Only repositories the person mainly writes are judged, and only those can be written to.
  RA-3 The first pass treats every repository as known; a later one is reported once as new.
  RA-4 Without a settings file nothing is read; without act nothing is written.
  RA-5 A proposal is one pull request, only where RIVET lands, and a closed one is a no.
  RA-6 One issue, rewritten in place, closed when nothing is left.
  RA-7 Where RIVET lands, the safe GitHub settings are set and logged; the rest is reported.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.context import generators, standard
from axiom.extensions.builtins.release import github_settings
from axiom.extensions.builtins.release import repo_align as R
from axiom.extensions.builtins.release import skills as release_skills
from axiom.infra.skills import SkillContext, SkillRegistry

NOW = datetime(2026, 12, 28, 21, 0, tzinfo=UTC)
GOOD_LANDER = "on:\n  issue_comment:\njobs:\n  a:\n    if: github.event.comment.user.type != 'Bot'\n    runs-on: ubuntu-slim\n"


def node(name, *, agents=None, claude=None, flows=("ci.yml", "rivet-lander.yml"), lander=GOOD_LANDER, config="", **more):
    def blob(text):
        return None if text is None else {"text": text}

    return {"nameWithOwner": name, "createdAt": "2026-12-20T00:00:00Z", "isEmpty": False, "isMirror": False,
            "defaultBranchRef": {"name": "main"}, "agents": blob(agents), "claude": blob(claude),
            "flows": {"entries": [{"name": f} for f in flows]} if flows else None,
            "lander": blob(lander), "config": blob(config), **more}


class Hub:
    def __init__(self, *nodes, authors=None, runs=(), pulls=(), files=None):
        self.nodes, self.authors, self.runs = list(nodes), authors or {}, list(runs)
        self.pulls, self.files, self.issues = list(pulls), files or {}, []
        self.writes: list[tuple[str, object]] = []
        self.comments: list[str] = []
        self.admin, self.required, self.patched = True, ["test"], []
        self.settings: dict[str, object] = {"delete_branch_on_merge": True}

    def __call__(self, args, body):
        line = " ".join(args)
        if line == "api user":
            return json.dumps({"login": "owner", "id": 7})
        if line.startswith("api graphql") and "-f name=" in line:
            flow = "on: pull_request\njobs:\n  test: {}\n"
            return json.dumps({"data": {"repository": {"flows": {"entries": [{"name": "ci.yml", "object": {"text": flow}}]}}}})
        if line.startswith("api graphql"):
            return json.dumps({"data": {"repositoryOwner": {"repositories": {
                "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": self.nodes}}}})
        if m := re.match(r"api repos/(\S+)/contributors", line):
            return json.dumps([{"login": "app[bot]", "type": "Bot"}, {"login": self.authors.get(m[1], "owner"), "type": "User"}])
        if re.fullmatch(r"api repos/[^/ ]+/[^/ ]+", line):
            return json.dumps({"default_branch": "main", "permissions": {"admin": self.admin}, **self.settings})
        if line.endswith("/protection"):
            raise R.Unread("gh: Branch not protected (HTTP 404)")
        if "/rules/branches/" in line:
            return json.dumps([{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": c} for c in self.required]}}])
        if line.startswith("api -X PATCH"):
            self.patched.append((args[-1], body))
            self.settings.update(body)
            return json.dumps(self.settings)
        if "/actions/" in line:
            only = re.search(r"/workflows/(\w+)/", line)
            found = [r for r in self.runs if not only or r["workflow_id"] == only[1]]
            return json.dumps({"total_count": len(found), "workflow_runs": found})
        if m := re.match(r"api repos/\S+/contents/(\S+)", line):
            if m[1] not in self.files:
                raise R.Unread("gh: Not Found (HTTP 404)")
            return self.files[m[1]]
        if "/pulls?state=all" in line:
            return json.dumps(self.pulls)
        if "/git/ref/heads/" in line:
            return json.dumps({"object": {"sha": "base"}})
        if line.startswith("issue list"):
            return json.dumps(self.issues)
        self.writes.append((line, body))
        if line.startswith("issue create"):
            self.issues = [{"number": 5, "title": R.TITLE, "body": args[-1], "url": "https://x/5"}]
            return "https://x/5\n"
        if line.startswith("issue edit"):
            self.issues[0]["body"] = args[-1]
        if line.startswith("issue comment"):
            self.comments.append(args[-1])
        if line.startswith("issue close"):
            self.issues = []
        if line.startswith("api -X POST") and line.endswith("/pulls"):
            return json.dumps({"html_url": "https://x/pull/9"})
        return json.dumps({"sha": "new"})


def survey(hub, tmp_path, *, propose=False, write=True, now=NOW, **more):
    return R.survey(R.Settings(owners=("acme",), home="acme/home", propose=propose, **more), tmp_path,
                    run=hub, now=now, write=write)


# ---- RA-1


@pytest.mark.parametrize("text", ["# A\n\nmine\n", "# A\n\nmine", "# A\r\nmine\n\n"])
def test_ra1_own_text_is_kept_and_a_second_pass_changes_nothing(text):
    once = R.aligned(text, "acme/a")
    assert once.startswith(text) and once.count(R.BEGIN) == 1
    assert R.aligned(once, "acme/a") == once
    old = once.replace("push once", "push twice") + "\nmore of mine\n"
    assert R.section_state(old) == "outdated"
    assert R.aligned(old, "acme/a") == once + "\nmore of mine\n"
    # The section names no command: a site may call it something else. An older note is still current.
    assert "`axi" not in R.BLOCK
    older = once.replace("Managed by RIVET.", "Managed by RIVET (`axi release repo-align`).")
    assert older != once and R.aligned(older, "acme/a") == older


def test_ra1_broken_markers_are_left_for_a_person():
    text = f"# A\n{R.BEGIN}\nhalf\n"
    assert R.aligned(text, "acme/a") == text


# ---- the rules


def judged(**kw):
    n = node("acme/a", **kw)
    hub = Hub(n)
    repo = R.read_owner("acme", hub)[0]
    return [f.text for f in R.judge(repo)]


def test_a_repository_in_line_has_no_finding():
    assert judged(agents=R.aligned("# A\n", "acme/a"), claude="AGENTS.md") == []


def test_what_the_rules_find():
    assert judged() == ["has no AGENTS.md"]
    assert judged(agents="# A\n") == ["AGENTS.md says nothing about CI cost"]
    text = R.aligned("# A\n", "acme/a")
    assert "never mentions AGENTS.md" in judged(agents=text, claude="# other rules\n")[0]
    assert judged(agents=text, claude="Read AGENTS.md first.\n") == []
    gone = R.aligned("Checks run in `.github/workflows/old.yml` and `07-gone.yml`; see `ci.yml` and `values.yml`.\n", "acme/a")
    assert judged(agents=gone) == ["AGENTS.md names workflows that do not exist: 07-gone.yml, old.yml"]
    assert "RIVET lands here" in judged(agents=R.aligned("Then run gh pr merge --auto.\n", "acme/a"))[0]
    assert judged(agents=R.aligned("Never run gh pr merge.\n", "acme/a")) == []
    assert judged(agents="# A\n", flows=(), lander=None) == ["has no workflow, so nothing checks a change"]


def test_the_file_an_agent_really_reads():
    text = R.aligned("# A\n", "acme/a")
    assert judged(agents="CLAUDE.md", claude=text) == []  # AGENTS.md is a link to CLAUDE.md
    assert judged(claude="# A\n") == ["CLAUDE.md says nothing about CI cost"]


def test_the_landing_setup():
    text = R.aligned("# A\n", "acme/a")
    old = "on:\n  issue_comment:\njobs:\n  a:\n    runs-on: ubuntu-24.04\n"
    both = '[raci]\nauto_allowed = ["merge", "rerun"]\nneeds_approval = ["merge", "close"]\n'
    found = judged(agents=text, lander=old, config=both)
    assert found == ["RIVET runs on a bigger runner than it needs", "a bot's comment starts a RIVET run",
                     "merge listed as both allowed and needing approval; allowed wins",
                     "ci_start is in neither list, so RIVET never starts missing checks"]
    assert judged(agents=text, config="not [toml") == [".axiom/release-lander.toml cannot be read"]


# ---- RA-2, RA-3, RA-6


def test_ra2_other_peoples_repositories_are_not_judged(tmp_path):
    hub = Hub(node("acme/theirs"), authors={"acme/theirs": "someone"})
    out = survey(hub, tmp_path, propose=True)
    assert out["judged"] == 0 and out["findings"] == {} and out["proposed"] == {} and hub.writes == []


def test_ra3_a_new_repository_is_announced_once(tmp_path):
    fine = R.aligned("# A\n", "acme/a")
    hub = Hub(node("acme/a", agents=fine))
    assert survey(hub, tmp_path)["new"] == [] and hub.issues == []
    hub.nodes.append(node("acme/b", agents=fine, flows=("ci.yml",), lander=None))
    out = survey(hub, tmp_path)
    assert out["new"] == ["acme/b"] and "acme/b: made 2026-12-20, has CI, no RIVET" in hub.issues[0]["body"]
    assert survey(hub, tmp_path)["new"] == []
    survey(hub, tmp_path, now=NOW + timedelta(days=15))
    assert hub.issues == []


def test_ra6_one_issue_rewritten_in_place(tmp_path):
    hub = Hub(node("acme/a", agents="# A\n"))
    survey(hub, tmp_path)
    before = len(hub.writes)
    survey(hub, tmp_path)
    assert len(hub.writes) == before, "nothing changed, nothing written"
    hub.nodes.append(node("acme/b"))
    survey(hub, tmp_path)
    assert hub.comments == ["New: acme/b"] and len(hub.issues) == 1


def test_an_owner_that_cannot_be_read_is_not_all_clear(tmp_path):
    class Half(Hub):
        def __call__(self, args, body):
            if "owner=gone" in args:
                raise R.Unread("HTTP 502")
            return super().__call__(args, body)

    hub = Half(node("acme/a", agents=R.aligned("# A\n", "acme/a")))
    out = R.survey(R.Settings(owners=("acme", "gone"), home="acme/home"), tmp_path, run=hub, now=NOW)
    assert out["errors"] == ["gone: HTTP 502"] and "HTTP 502" in hub.issues[0]["body"]


# ---- RA-4


def skill(tmp_path, hub, **params):
    registry = SkillRegistry()
    release_skills.bind(registry)
    ctx = SkillContext(registry=registry, state_dir=tmp_path, logger=logging.getLogger("t"), user_prompt=None)
    return release_skills.repo_align({"_gh": hub, **params}, ctx)


def test_ra4_inert_until_armed_and_a_read_writes_nothing(tmp_path):
    def never(*_):
        raise AssertionError("nothing may be read")

    assert skill(tmp_path, never, scheduled=True).value["armed"] is False
    path = R.settings_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text('owners = ["acme"]\nhome = "acme/home"\npropose = true\n')
    hub = Hub(node("acme/a"))
    assert skill(tmp_path, hub).value["findings"] == {"acme/a": ["has no AGENTS.md"]}
    assert hub.writes == [] and not R._seen_path(tmp_path).exists()
    path.write_text('owners = ["acme"]\n')
    assert not skill(tmp_path, never).ok


# ---- RA-5


def test_ra5_one_pull_request_with_the_generated_files(tmp_path):
    copy = generators.TARGETS[3].render("# A\n")
    hub = Hub(node("acme/a", agents="# A\n"), files={"GEMINI.md": copy, ".junie/guidelines.md": "hand written"})
    out = survey(hub, tmp_path, propose=True)
    assert out["proposed"] == {"acme/a": "https://x/pull/9"}
    tree = next(b["tree"] for line, b in hub.writes if line.endswith("/git/trees"))
    want = R.aligned("# A\n", "acme/a")
    assert {e["path"]: e["content"] for e in tree} == {"AGENTS.md": want, "GEMINI.md": generators.TARGETS[3].render(want)}
    commit = next(b for line, b in hub.writes if line.endswith("/git/commits"))
    assert "Signed-off-by: owner <7+owner@users.noreply.github.com>" in commit["message"]


def test_ra5_a_missing_file_is_created_with_its_link():
    tree = R.changes(R.Repo("acme/a", lander="x"), Hub())
    assert [(e["path"], e["mode"]) for e in tree] == [("AGENTS.md", "100644"), ("CLAUDE.md", "120000")]


def test_ra5_closed_means_no_until_the_text_changes(tmp_path):
    no = {"state": "closed", "merged_at": None, "html_url": "u", "body": R._stamp()}
    hub = Hub(node("acme/a", agents="# A\n"), pulls=[no])
    assert survey(hub, tmp_path, propose=True)["proposed"] == {}
    hub.pulls = [{**no, "body": "<!-- repo-align older -->"}]
    assert survey(hub, tmp_path, propose=True)["proposed"] == {"acme/a": "https://x/pull/9"}


def test_ra5_not_where_told_not_to_and_not_where_rivet_does_not_land(tmp_path):
    hub = Hub(node("acme/a", agents="# A\n"), node("acme/b", agents=None, lander=None, flows=("ci.yml",)))
    assert survey(hub, tmp_path, propose=True, propose_skip=("Acme/A",))["proposed"] == {}
    many = Hub(*(node(f"acme/r{i}") for i in range(5)))
    assert len(survey(many, tmp_path, propose=True)["proposed"]) == 3


def test_an_adopted_standard_section_is_refreshed_too():
    old = f"# A\n\n{standard.BLOCK_BEGIN}\nold\n{standard.BLOCK_END}\n"
    assert standard.block_state(R.aligned(old, "acme/a")) == "current"


# ---- the measure


def test_a_push_soon_after_another_is_counted_once_per_commit():
    def run(sha, minute, branch="b", conclusion="success", name="CI"):
        return {"head_branch": branch, "head_sha": sha, "conclusion": conclusion, "name": name, "workflow_id": name[:2],
                "created_at": f"2026-12-27T10:{minute:02d}:00Z"}

    hub = Hub(runs=[run("1", 0), run("1", 1, name="Lint"), run("2", 9), run("3", 40), run("4", 45, branch="c"),
                    run("5", 41, conclusion="skipped"), run("6", 42, name="RIVET lander")])
    assert R.repeat_pushes("acme/a", hub, now=NOW) == (4, 1)


# ---- RA-7


def test_ra7_the_daily_run_sets_the_safe_settings_and_reports_the_rest(tmp_path):
    fine = R.aligned("# A\n", "acme/a")
    hub = Hub(node("acme/a", agents=fine))
    hub.settings, hub.required = {"delete_branch_on_merge": False}, ["test", "gone"]
    out = survey(hub, tmp_path, write=False)
    assert hub.patched == [] and "would set delete_branch_on_merge: false -> true" in out["text"]
    out = survey(hub, tmp_path)
    assert hub.patched == [("repos/acme/a", {"delete_branch_on_merge": True})]
    assert list(out["settings_changed"]) == ["acme/a"] and "GitHub settings changed" in hub.issues[0]["body"]
    assert "`gone`" in hub.issues[0]["body"]
    assert '"old": false' in github_settings.log_path(tmp_path).read_text()


@pytest.mark.parametrize("more", [{"propose_skip": ("Acme/A",)}, {"github_settings": False}])
def test_ra7_this_node_can_say_hands_off(tmp_path, more):
    hub = Hub(node("acme/a", agents=R.aligned("# A\n", "acme/a")))
    hub.settings = {"delete_branch_on_merge": False}
    out = survey(hub, tmp_path, **more)
    assert hub.patched == [] and "would set delete_branch_on_merge" in out["findings"]["acme/a"][0]


def test_ra7_no_admin_rights_is_one_line_and_no_failure(tmp_path):
    hub = Hub(node("acme/a", agents="# A\n"), node("acme/b", agents="# A\n"))
    hub.admin, hub.settings = False, {}
    out = survey(hub, tmp_path)
    assert out["errors"] == [] and out["text"].count("No admin rights") == 1 and "acme/a, acme/b" in out["text"]
    assert hub.patched == []


def test_ra7_not_where_rivet_does_not_land(tmp_path):
    hub = Hub(node("acme/a", agents="# A\n", lander=None))
    hub.settings = {"delete_branch_on_merge": False}
    survey(hub, tmp_path)
    assert hub.patched == []
