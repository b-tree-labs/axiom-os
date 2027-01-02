"""``axi release dials``: see and change a repository's velocity, quality and cost.

Acceptance:
  DL-6 The package and the landing action come to the same settings for every combination.
  DL-7 It shows what is set, what RIVET does because of it, and the month's spend; it writes nothing.
  DL-8 A change touches the dials and nothing else in the file, comments included.
  DL-9 Changing is a command, never an MCP tool, and opens one pull request.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from itertools import product
from pathlib import Path

import pytest

from axiom.extensions.builtins.release import cli, dials
from axiom.extensions.builtins.release import skills as release_skills
from axiom.extensions.builtins.release.repo_align import Unread

NOW = datetime(2027, 1, 5, tzinfo=UTC)
CONFIG = """# How RIVET lands here
[queue]
batch = true  # test together

[dials]
velocity = "normal"
cost = "normal"  # the owner asked

[reminders]
assignee = "octo"
"""
ISSUE = "<!-- ci-budget month=2027-01 -->\n**$41.20** of a **$500.00** budget"


class Hub:
    def __init__(self, config: str | None = CONFIG, issues=(ISSUE,), pulls=()):
        self.config, self.issues, self.pulls, self.writes = config, issues, list(pulls), []

    def __call__(self, args, body=None):
        path = args[-1]
        if "-X" in args:
            self.writes.append((args[2], path, body))
            return json.dumps({"sha": "c" * 40, "html_url": "https://github.com/o/r/pull/9"})
        if "/contents/" in path:
            if self.config is None:
                raise Unread("gh: Not Found (HTTP 404)")
            return self.config
        if "/issues?" in path:
            return json.dumps([{"body": text} for text in self.issues])
        if "/pulls?" in path:
            return json.dumps(self.pulls)
        if "/git/ref/" in path:
            return json.dumps({"object": {"sha": "a" * 40}})
        if path == "user":
            return json.dumps({"login": "octo", "id": 7})
        return json.dumps({"default_branch": "main"})


def _action():
    root = Path(__file__).resolve()
    path = next((p / "actions/rivet-land/scripts/rivet_dials.py" for p in root.parents
                 if (p / "actions/rivet-land/scripts/rivet_dials.py").exists()), None)
    if path is None:
        pytest.skip("the landing action is not in this checkout")
    spec = importlib.util.spec_from_file_location("rivet_dials_action", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_dl6_the_action_and_the_package_agree():
    action = _action()
    for levels in product(dials.LEVELS, repeat=3):
        table = dict(zip(dials.NAMES, levels, strict=True))
        assert asdict(action.settings({"dials": table})) == asdict(dials.settings(table)), table
    assert asdict(action.Settings()) == asdict(dials.Settings())


def test_dl7_it_shows_what_is_set_and_what_it_does():
    hub = Hub()
    value = dials.dials("o/r", {}, run=hub, now=NOW)
    assert value["levels"] == {"velocity": "normal", "quality": "normal", "cost": "normal"}
    assert "fewer than 4" in value["text"] and "$41.20 of $500.00 in 2027-01" in value["text"]
    assert hub.writes == []


def test_dl7_a_preview_says_only_what_differs():
    text = dials.dials("o/r", {"cost": "high"}, run=Hub(), now=NOW)["text"]
    after = text.split("With cost high:")[1]
    assert "fewer than 6" in after and "30 minutes" in after and "60%" in after
    assert "Full suite" not in after and "--cost high --act" in after
    assert "Already set" in dials.dials("o/r", {"cost": "normal"}, run=Hub(), now=NOW)["text"]


def test_dl7_no_dials_and_a_setting_by_hand_are_said():
    text = dials.dials("o/r", {}, run=Hub("[queue]\nbatch_fill_minutes = 5\n", ()), now=NOW)["text"]
    assert "no dials set" in text and "batch_fill_minutes" in text and "no budget report" in text
    old = ISSUE.replace("2027-01", "2026-12")
    assert "no report for this month yet" in dials.dials("o/r", {}, run=Hub(issues=(old,)), now=NOW)["text"]


def test_a_daily_cap_is_not_the_months_figure():
    from axiom.extensions.builtins.release import push_advice

    capped = "<!-- ci-budget month=2027-01 daily=2027-01-05 -->\n**$17.00** of a **$16.00** budget"
    assert "$41.20 of $500.00" in dials.dials("o/r", {}, run=Hub(issues=(capped, ISSUE)), now=NOW)["text"]
    rows = [{"author": {"login": "github-actions"}, "updatedAt": "2027-01-04T20:00:00Z", "body": text}
            for text in (ISSUE, capped)]
    assert push_advice.budget(rows, now=NOW) == ("stop", "$17 of today's $16 CI budget is used")


def test_dl8_a_change_touches_nothing_else():
    after = dials.edited(CONFIG, {"cost": "high", "quality": "low"})
    assert 'cost = "high"  # the owner asked' in after and 'quality = "low"' in after
    kept = [line for line in CONFIG.splitlines() if not line.startswith("cost")]
    assert [line for line in after.splitlines() if not line.startswith(("cost", "quality"))] == kept
    added = dials.edited("[queue]\nbatch = true\n", {"cost": "high"})
    assert added.startswith("[queue]\nbatch = true\n") and added.endswith('[dials]\ncost = "high"\n')
    with pytest.raises(ValueError, match="by hand"):
        dials.edited('dials = { cost = "low" }\n', {"cost": "high"})


def test_dl9_a_change_is_one_pull_request():
    hub = Hub()
    result = release_skills.dials_set({"repo": "o/r", "cost": "high", "_gh": hub}, None)
    assert result.ok and result.value["pull_request"].endswith("/pull/9")
    (tree,) = (body for _, path, body in hub.writes if path.endswith("/git/trees"))
    assert [item["path"] for item in tree["tree"]] == [dials.CONFIG]
    (commit,) = (body for _, path, body in hub.writes if path.endswith("/git/commits"))
    assert "Signed-off-by: octo <7+octo@users.noreply.github.com>" in commit["message"]
    again = Hub(pulls=[{"html_url": "https://github.com/o/r/pull/3"}])
    assert release_skills.dials_set({"repo": "o/r", "cost": "high", "_gh": again}, None).value["pull_request"].endswith("/3")
    assert again.writes == []
    same = Hub()
    assert release_skills.dials_set({"repo": "o/r", "cost": "normal", "_gh": same}, None).ok and same.writes == []


@pytest.mark.parametrize("params", [{"repo": "r"}, {"repo": "o/r", "cost": "extreme"}])
def test_a_wrong_word_is_refused(params):
    assert not release_skills.dials({**params, "_gh": Hub()}, None).ok
    assert not release_skills.dials_set({**params, "_gh": Hub()}, None).ok


def test_setting_nothing_or_a_repository_without_rivet_is_refused():
    assert not release_skills.dials_set({"repo": "o/r", "_gh": Hub()}, None).ok
    result = release_skills.dials({"repo": "o/r", "_gh": Hub(None)}, None)
    assert not result.ok and "RIVET does not land there" in result.errors[0]


def test_dl9_reading_is_a_tool_and_changing_is_a_command():
    registry = release_skills.bind_default()
    assert "mcp" in registry.spec("release.dials").surfaces and registry.spec("release.dials").risk == "read"
    assert registry.spec("release.dials_set").surfaces == ("cli",)
    args = cli.build_parser().parse_args(["dials", "--repo", "o/r", "--cost", "high", "--act"])
    assert args.cost == "high" and args.act and "dials" in cli._NON_REPO_VERBS
