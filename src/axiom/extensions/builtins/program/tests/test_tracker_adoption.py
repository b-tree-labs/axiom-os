# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Every epic and task on the home tracker becomes a schedule item.

A tracker issue that fits the Program -> Lane -> Epic -> Task convention is
*adopted*: the feeder creates the schedule item for it, with its lane, owner,
parent, programs and the tracker binding. Lane-definition and program issues
stay what they are (a lane, a program), never items. Hand edits to an item
are never overwritten. Every name here is invented.
"""

from __future__ import annotations

import copy
import json
import logging

import pytest

from axiom.extensions.builtins.program.model import ProgramData, validate_program
from axiom.extensions.builtins.program.skills import sync
from axiom.extensions.builtins.program.skills._capture import TrackerIssue, attribute_and_overlay
from axiom.extensions.builtins.program.skills._work import body_structure_fields
from axiom.extensions.builtins.program.skills.sources import GitHubSource
from axiom.extensions.builtins.program.tests.conftest import GENERIC_PROGRAM
from axiom.infra.skills import SkillContext, SkillRegistry

TRACKER = "example-org/program-tracker"


def _issue(ref, title, labels=(), *, state="open", body=None, updated="2026-11-08T00:00:00Z"):
    return TrackerIssue(
        ref=ref,
        title=title,
        state=state,
        labels=tuple(labels),
        updated_at=updated,
        **body_structure_fields(body, TRACKER),
    )


ROOT = _issue(1, "Example umbrella (root)", body="Owner: Casey Example\n")
PROGRAM = _issue(
    101, "Program: Example One", ["epic"], body=f"Parent: https://github.com/{TRACKER}/issues/1\n"
)
LANE_ALPHA = _issue(
    2, "Lane: Alpha", ["lane:alpha"], state="closed", body="Owner: Casey Example\nKind: lane\n"
)
LANE_GAMMA = _issue(
    3, "Lane: Gamma Work", ["lane:gamma"], state="closed", body="Kind: lane (a label on items)\n"
)
EPIC = _issue(
    10,
    "Ship the example service",
    ["epic", "lane:alpha", "program:example-one"],
    body=f"Owner: Dana Example\nDone when: it ships\nParent: https://github.com/{TRACKER}/issues/101\n",
)
TASK = _issue(
    11,
    "Write the example service's first page",
    ["lane:gamma", "program:example-one"],
    body="Owner: Casey Example\nParent: #10\n",
)
DONE_TASK = _issue(
    12,
    "Old finished task",
    ["lane:alpha", "program:example-one"],
    state="closed",
    body="Parent: #10\n",
)
STRAY_OPEN = _issue(90, "A note with no labels")
STRAY_CLOSED = _issue(91, "A closed note", state="closed")

ALL = [ROOT, PROGRAM, LANE_ALPHA, LANE_GAMMA, EPIC, TASK, DONE_TASK, STRAY_OPEN, STRAY_CLOSED]


def _raw():
    raw = copy.deepcopy(GENERIC_PROGRAM)
    raw["program"]["tracker"] = {"kind": "github", "host": "github.com", "repo": TRACKER}
    raw["program"].pop("children", None)
    # i-one is bound to the epic's issue and carries hand edits.
    raw["schedule"][0]["issue"] = 10
    raw["schedule"][0]["label"] = "Hand-written label"
    return raw


def _adopted(result):
    return {
        i["issue"]: i
        for i in result.raw["schedule"]
        if isinstance(i, dict) and i.get("adopted_from")
    }


class TestAdoption:
    def test_every_epic_and_task_gets_an_item(self):
        result = attribute_and_overlay(ProgramData(raw=_raw()), ALL, [], system="github")
        adopted = _adopted(result)
        # the epic is already bound to i-one; the open task and the closed task are adopted
        assert sorted(adopted) == [11, 12]
        task = adopted[11]
        assert task["id"] == "github-11"
        assert task["label"] == "Write the example service's first page"
        assert task["lane"] == "gamma"
        assert task["owner"] == "@casey:example-org"
        assert task["parent"] == "i-one"  # the epic's item, resolved from Parent: #10
        assert task["programs"] == ["example-one"]
        assert task["status"] == "proposed"
        assert task["tracker"]["ref"] == 11 and task["tracker"]["system"] == "github"
        assert validate_program(result.raw, require_listed_owners=True) == []

    def test_a_closed_epic_or_task_is_adopted_as_delivered(self):
        result = attribute_and_overlay(ProgramData(raw=_raw()), ALL, [], system="github")
        done = _adopted(result)[12]
        assert done["delivery"] == "done" and done["pct"] == 100
        assert "closed" in done["progress_basis"]["delivery"]["basis"]

    def test_lane_and_program_issues_are_not_items(self):
        result = attribute_and_overlay(ProgramData(raw=_raw()), ALL, [], system="github")
        bound = {i.get("issue") for i in result.raw["schedule"]}
        assert not bound & {1, 2, 3, 101}
        # the lane issue binds to its lane; a lane only the tracker names is created
        lanes = {lane["id"]: lane for lane in result.raw["lanes"]}
        assert lanes["alpha"]["issue"] == 2
        assert lanes["gamma"] == {"id": "gamma", "name": "Gamma Work", "issue": 3}
        assert not [
            f
            for f in result.findings
            if f["kind"] == "untracked_issue" and f["subject"] in (1, 2, 3, 101)
        ]

    def test_hand_edits_are_never_overwritten(self):
        result = attribute_and_overlay(ProgramData(raw=_raw()), ALL, [], system="github")
        one = next(i for i in result.raw["schedule"] if i["id"] == "i-one")
        assert one["label"] == "Hand-written label"
        assert one["owner"] == "@casey:example-org"
        assert one["start"] == "2026-10-05" and one["status"] == "proposed"
        assert "adopted_from" not in one

    def test_a_hand_edit_to_an_adopted_item_survives_the_next_pass(self):
        first = attribute_and_overlay(ProgramData(raw=_raw()), ALL, [], system="github")
        raw = copy.deepcopy(first.raw)
        task = next(i for i in raw["schedule"] if i["id"] == "github-11")
        task["label"] = "Renamed by a person"
        task["lane"] = "beta"
        renamed = _issue(
            11,
            "Renamed on the tracker",
            ["lane:alpha", "program:example-one"],
            body="Owner: Casey Example\nParent: #10\n",
        )
        second = attribute_and_overlay(ProgramData(raw=raw), [renamed], [], system="github")
        again = next(i for i in second.raw["schedule"] if i["id"] == "github-11")
        assert again["label"] == "Renamed by a person" and again["lane"] == "beta"

    def test_an_untouched_adopted_item_follows_the_tracker(self):
        first = attribute_and_overlay(ProgramData(raw=_raw()), ALL, [], system="github")
        renamed = _issue(
            11,
            "Renamed on the tracker",
            ["lane:alpha", "program:example-one"],
            body="Owner: Casey Example\nParent: #10\n",
        )
        second = attribute_and_overlay(first.program, [renamed], [], system="github")
        again = next(i for i in second.raw["schedule"] if i["id"] == "github-11")
        assert again["label"] == "Renamed on the tracker" and again["lane"] == "alpha"

    def test_an_unclassifiable_issue_is_reported_and_a_closed_one_is_not(self):
        result = attribute_and_overlay(ProgramData(raw=_raw()), ALL, [], system="github")
        untracked = {f["subject"]: f for f in result.findings if f["kind"] == "untracked_issue"}
        assert set(untracked) == {90}
        assert untracked[90]["adoptable"] is False

    def test_adoption_is_idempotent(self):
        first = attribute_and_overlay(ProgramData(raw=_raw()), ALL, [], system="github")
        second = attribute_and_overlay(first.program, ALL, [], system="github")
        assert first.raw == second.raw

    def test_adoption_can_be_switched_off(self):
        raw = _raw()
        raw["program"]["tracker"]["adopt"] = False
        result = attribute_and_overlay(ProgramData(raw=raw), ALL, [], system="github")
        assert _adopted(result) == {}
        assert {11, 12} <= {f["subject"] for f in result.findings if f["kind"] == "untracked_issue"}

    def test_adopt_must_be_a_boolean(self):
        raw = _raw()
        raw["program"]["tracker"]["adopt"] = "yes"
        assert any("tracker.adopt" in e for e in validate_program(raw))


# ---------------------------------------------------------------------------
# Through the live feeder: a node whose cursor already passed the orphans
# ---------------------------------------------------------------------------


class CursorClient:
    """Returns only issues updated after the cursor, as GitHub does."""

    def __init__(self, issues):
        self._issues = issues
        self.since = []

    def ping(self):
        return True

    def whoami(self):
        return "app:12345"

    def project_readable(self):
        return True

    def issues(self, since):
        self.since.append(since)
        return [i for i in self._issues if since is None or (i.updated_at or "") >= since]

    def merge_requests(self, since):
        return []

    def commits(self, host, repo):
        return None

    def issue_readable(self, ref):
        return True


@pytest.fixture
def node(tmp_path):
    state = tmp_path / "state"
    (state / "program").mkdir(parents=True)
    raw = _raw()
    raw["program"]["feeders"] = ["github"]
    # What a node looks like before adoption existed: the orphans were seen
    # once, reported, and the cursor moved past them.
    raw["capture"] = {
        "findings": [
            {
                "kind": "untracked_issue",
                "subject": 11,
                "detail": "github issue 11 has no schedule item",
            },
        ]
    }
    (state / "program" / "data.json").write_text(json.dumps(raw), encoding="utf-8")
    watchers = state / "program" / "watchers"
    watchers.mkdir()
    (watchers / f"github_{TRACKER.replace('/', '_')}.json").write_text(
        json.dumps({"cursor": "2026-11-20T00:00:00Z", "last_polled_at": "2026-11-20T00:00:00Z"})
    )
    return SkillContext(
        registry=SkillRegistry(),
        state_dir=state,
        logger=logging.getLogger("t"),
        user_prompt=None,
        surface="cli",
    )


def _source(node, client):
    return GitHubSource(
        node.state_dir / "program" / "data.json",
        client=client,
        state_dir=node.state_dir,
        link_checker=type(
            "LC", (), {"issue_readable": lambda s, r: True, "url_resolves": lambda s, u: True}
        )(),
    )


class TestStandingOrphansAreAdopted:
    def test_a_standing_orphan_forces_one_full_read_and_is_adopted(self, node):
        client = CursorClient(ALL)
        result = sync.run({"_sources": [_source(node, client)]}, node)
        assert result.ok, result.errors
        assert client.since == [None]  # the cursor was set aside for the re-read
        raw = json.loads((node.state_dir / "program" / "data.json").read_text())
        assert {"github-11", "github-12"} <= {i["id"] for i in raw["schedule"]}
        kinds = {(f["kind"], f["subject"]) for f in raw["capture"]["findings"]}
        assert ("untracked_issue", 11) not in kinds
        added = [c for c in result.value["changes"] if c["kind"] == "item_added"]
        assert {c["subject"] for c in added} >= {"github-11", "github-12"}

    def test_once_adopted_the_next_sync_reads_from_the_cursor(self, node):
        client = CursorClient(ALL)
        sync.run({"_sources": [_source(node, client)]}, node)
        sync.run({"_sources": [_source(node, client)]}, node)
        assert client.since[0] is None and client.since[1] is not None

    def test_a_program_issue_reported_before_clears_once_seen(self, node):
        path = node.state_dir / "program" / "data.json"
        raw = json.loads(path.read_text())
        raw["capture"]["findings"].append(
            {"kind": "untracked_issue", "subject": 101, "detail": "x"}
        )
        path.write_text(json.dumps(raw))
        sync.run({"_sources": [_source(node, CursorClient(ALL))]}, node)
        raw = json.loads(path.read_text())
        assert not [
            f
            for f in raw["capture"]["findings"]
            if f["kind"] == "untracked_issue" and f["subject"] == 101
        ]


def test_a_tracker_read_stamps_the_program_as_of(node):
    from datetime import UTC, datetime

    source = _source(node, CursorClient(ALL))
    source._now = lambda: datetime(2026, 11, 30, 15, tzinfo=UTC)
    assert sync.run({"_sources": [source]}, node).ok
    raw = json.loads((node.state_dir / "program" / "data.json").read_text())
    assert raw["program"]["as_of"] == "2026-11-30"
