# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A stacked pull request waits for its parent (#2352); a red main can be fixed (#2760).

Acceptance rows:

ST-1  a three-deep stack: the bottom lands, the middle and the top wait and name their parent
ST-2  the parent landed: the child is retargeted and brought up to date, and not landed yet
ST-3  the parent closed unmerged, or nothing lands the base: a person is told, nothing lands
ST-4  a parent that cannot be read, or a repository that may not merge: the child waits
ST-5  every pull request on main: nothing more is read
ST-6  the rule is the shared action's rule
ST-7  the report and the ledger name the wait
RM-1  main red, two green pull requests, one labelled fixes-main: only that one lands
RM-2  main red, two labelled: one lands
RM-3  main red and the labelled one is not green, or is a draft: nothing lands, and it says so
RM-4  main green: the label changes nothing
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path

import pytest

from axiom.extensions.builtins.release.fixes import Diagnosis, Fix
from axiom.extensions.builtins.release.lander import skill as lander_skill
from axiom.extensions.builtins.release.lander import stacks
from axiom.extensions.builtins.release.lander.actor import run_actor
from axiom.extensions.builtins.release.lander.config import parse_config
from axiom.extensions.builtins.release.lander.decisions import decision_for
from axiom.extensions.builtins.release.lander.model import OpenPull
from axiom.extensions.builtins.release.lander.report import build_report
from axiom.extensions.builtins.release.lander.verdict import verdict_for
from axiom.extensions.builtins.release.release_lock import NullLockForge
from axiom.infra.orchestrator.approval import ApprovalGate
from axiom.infra.orchestrator.approval_store import InMemoryActionStore
from axiom.infra.skills import SkillContext, SkillRegistry

REPO = "owner/name"
HEAD = "c" * 40
ROOT = Path(__file__).resolve().parents[6]
RAW = 'mode = "warn"\n[raci]\napprovers = ["@ada:local"]\nauto_allowed = ["merge", "update_branch"]\n'


class _Effects:
    def __init__(self) -> None:
        self.landed: list[int] = []
        self.moved: list[tuple] = []

    def head(self, number):
        return HEAD

    def rerun(self, number, sha):
        return "passing"

    def land(self, number, sha, method):
        self.landed.append(number)

    def retarget(self, number, base):
        self.moved.append(("base", number, base))

    def update_branch(self, number, sha):
        self.moved.append(("update", number, sha))
        return "d" * 40

    def add_label(self, number, label):
        pass

    def remove_label(self, number, label):
        pass


class _Fixes:
    name = "fake"

    def diagnose(self, pull):
        return Diagnosis("clear", "green", pull.files)

    def draft(self, diagnosis, pull):
        return Fix(summary="land", kind="land")


def _pull(number: int, base: str = "main", **over) -> OpenPull:
    fields = {"number": number, "title": "t", "head_sha": HEAD, "head_ref": f"b{number}", "base_ref": base,
              "files": (f"src/a{number}.py",), "checks": "passing", "mergeable": True}
    return OpenPull(**{**fields, **over})


class _Gh:
    """``gh`` with the pull requests of each head branch."""

    def __init__(self, parents: dict[str, list[dict]], *, broken: bool = False) -> None:
        self.parents, self.broken, self.calls = parents, broken, []

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["repo", "view"]:
            return json.dumps({"defaultBranchRef": {"name": "main"}})
        if self.broken:
            raise RuntimeError("no network")
        return json.dumps(self.parents.get(args[args.index("--head") + 1], []))


def _row(number: int, state: str, base: str = "main") -> dict:
    return {"number": number, "state": state, "baseRefName": base}


def _act(tmp_path, pulls, raw: str = RAW):
    effects = _Effects()
    result = run_actor(pulls, repo=REPO, config=parse_config(raw), state_dir=tmp_path, effects=effects,
                       gate=ApprovalGate(InMemoryActionStore()), provider=_Fixes(), environ={})
    return effects, {item.number: item for item in result.outcomes}


def test_st_1_the_bottom_lands_and_the_rest_wait_for_their_parent(tmp_path):
    gh = _Gh({"b1": [_row(1, "OPEN")], "b2": [_row(2, "OPEN", "b1")]})
    effects, out = _act(tmp_path, stacks.annotate(REPO, [_pull(1), _pull(2, "b1"), _pull(3, "b2")], gh))
    assert effects.landed == [1] and effects.moved == []
    assert (out[2].status, out[3].status) == ("skipped", "skipped")
    assert out[2].reason.startswith("stacked on #1") and out[3].reason.startswith("stacked on #2")


def test_st_2_a_landed_parent_retargets_and_refreshes_the_child(tmp_path):
    gh = _Gh({"b1": [_row(1, "MERGED")], "b2": [_row(2, "OPEN", "b1")]})
    effects, out = _act(tmp_path, stacks.annotate(REPO, [_pull(2, "b1"), _pull(3, "b2")], gh))
    assert effects.moved == [("base", 2, "main"), ("update", 2, HEAD)] and effects.landed == []
    assert out[2].status == "retargeted" and out[2].head_sha == "d" * 40
    assert out[3].reason.startswith("stacked on #2")


@pytest.mark.parametrize("parents", [[_row(1, "CLOSED")], []])
def test_st_3_a_base_nobody_lands_goes_to_a_person(tmp_path, parents):
    effects, out = _act(tmp_path, stacks.annotate(REPO, [_pull(2, "b1")], _Gh({"b1": parents})))
    assert effects.landed == [] and effects.moved == []
    assert out[2].status == "escalated" and out[2].reason.startswith("wrong base:")


def test_st_4_what_cannot_be_read_or_done_waits(tmp_path):
    effects, out = _act(tmp_path / "a", stacks.annotate(REPO, [_pull(2, "b1")], _Gh({}, broken=True)))
    assert effects.landed == [] and out[2].status == "skipped" and "looks again" in out[2].reason
    landed = stacks.annotate(REPO, [_pull(2, "b1")], _Gh({"b1": [_row(1, "MERGED")]}))
    for number, raw in enumerate((RAW.replace('"merge", ', ""), "land = false\n" + RAW)):
        effects, out = _act(tmp_path / str(number), landed, raw)
        assert effects.moved == [] and effects.landed == [] and out[2].status == "skipped"


def test_st_5_nothing_is_read_when_every_base_is_main():
    gh = _Gh({})
    pulls = [_pull(1), _pull(2)]
    assert stacks.annotate(REPO, pulls, gh) == pulls and gh.calls == []


def test_st_6_the_rule_is_the_shared_actions_rule():
    path = ROOT / "actions" / "rivet-land" / "scripts" / "rivet_queue.py"
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location("rivet_queue_for_parity", path)
        queue = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = queue
        spec.loader.exec_module(queue)
    finally:
        sys.path.remove(str(path.parent))
        sys.modules.pop("rivet_queue_for_parity", None)
    states = ("OPEN", "MERGED", "CLOSED")
    cases = [[], *[[_row(1, a)] for a in states], *[[_row(1, a), _row(2, b, "b9")] for a in states for b in states]]
    for base in ("main", "b1"):
        for parents in cases:
            ours, theirs = stacks.plan(base, "main", parents), queue.stack_plan(base, "main", parents)
            assert (ours.action, ours.new_base, ours.parent) == (theirs.action, theirs.new_base, theirs.parent)


def test_st_7_the_report_and_the_ledger_name_the_wait(tmp_path):
    waits, wrong = stacks.annotate(
        REPO, [_pull(2, "b1"), _pull(3, "gone")], _Gh({"b1": [_row(1, "OPEN")]})
    )
    report = build_report([waits, wrong], repo=REPO, config=parse_config(RAW), state_dir=tmp_path).to_dict()
    assert report["ready"] == []
    assert verdict_for(report, 2).state == "rivet" and "Stacked on #1" in verdict_for(report, 2).why[0]
    assert verdict_for(report, 3).state == "person"
    assert decision_for("skipped", waits.stack_reason) == ("hold", "stacked")
    assert decision_for("escalated", wrong.stack_reason) == ("hold", "wrong-base")
    assert decision_for("retargeted") == ("rerun", "retarget")


# -- a red main ---------------------------------------------------------------------


class _Head:
    def __init__(self, red: bool) -> None:
        self.red, self.sha = red, "a" * 40

    def line(self):
        return "main@aaaaaaaaaa"

    def to_dict(self):
        return {}


def _land(tmp_path, monkeypatch, pulls, *, red=True):
    from axiom.extensions.builtins.release.lander import actor

    for key in ("AXIOM_LANDER_KILL", "GITHUB_EVENT_NAME", "AXIOM_RELEASE_LOCK", "AXIOM_CI_BUDGET_STATE"):
        monkeypatch.delenv(key, raising=False)
    effects = _Effects()
    monkeypatch.setattr(actor, "GitEffects", lambda **_kw: effects)
    monkeypatch.setattr(actor, "resolve_fix_provider", lambda _name: _Fixes())
    monkeypatch.setattr(lander_skill, "_main_head", lambda *_a, **_kw: _Head(red))
    path = tmp_path / "lander.toml"
    path.write_text(RAW, encoding="utf-8")
    rows = [{"title": "t", "head_sha": HEAD, "head_ref": f"b{p['number']}", "files": ["src/a.py"],
             "checks": "passing", "mergeable": True, **p} for p in pulls]
    result = lander_skill.land(
        {"repo": REPO, "config": str(path), "act": True, "no_ci_lint": True, "pulls": rows,
         "_lock_forge": NullLockForge()},
        SkillContext(registry=SkillRegistry(), state_dir=tmp_path, logger=logging.getLogger("t")),
    )
    assert result.ok
    return effects.landed, result.value


FIX = {"labels": ["Fixes-Main"]}


def test_rm_1_only_the_pull_request_that_fixes_main_lands(tmp_path, monkeypatch, capsys):
    assert _land(tmp_path, monkeypatch, [{"number": 1}, {"number": 2, **FIX}])[0] == [2]


def test_rm_2_one_lands_and_the_other_waits_for_mains_result(tmp_path, monkeypatch, capsys):
    assert _land(tmp_path, monkeypatch, [{"number": 5, **FIX}, {"number": 3, **FIX}])[0] == [3]


@pytest.mark.parametrize("over", [{"checks": "failing"}, {"checks": "pending"}, {"draft": True}, {"labels": []}])
def test_rm_3_a_fix_that_is_not_proven_does_not_land(tmp_path, monkeypatch, capsys, over):
    landed, value = _land(tmp_path, monkeypatch, [{"number": 1}, {"number": 2, **FIX, **over}])
    assert landed == [] and value["stopped"] == "main-red"
    assert ("#2 says it fixes main" if "checks" in over else "labelled fixes-main") in value["reason"]


def test_rm_4_a_green_main_lands_everything_as_before(tmp_path, monkeypatch, capsys):
    assert _land(tmp_path, monkeypatch, [{"number": 1}, {"number": 2, **FIX}], red=False)[0] == [1, 2]
