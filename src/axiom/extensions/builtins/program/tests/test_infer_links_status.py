# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""CLERK links work to program items on its own, and derives status from it.

Three parts, each test-first:

1. **Inferred links.** Work that names no item is scored against every item
   from deterministic cues (a closing reference, an item number or id, the
   branch name, the lane's declared repositories, the owner, title and
   Done-when terms); a model-backed matcher, behind the gateway and local-only
   when declared, takes what is left. Every link carries a confidence and its
   reasons. A high-confidence link with a specific cue is applied under
   ``evidence_updates = "apply"``; everything else is a ``link_proposed``
   finding.
2. **Status from evidence.** Linked work merged or open is ``in_progress``;
   ``done`` needs a person's word (``delivery_confirmed``), never merges or a
   closed issue alone. ``not_started`` and ``no_evidence`` stay distinct, and a
   non-code item says it needs its owner's word.
3. **The owner ask.** An item with no fresh evidence past the threshold is a
   structured "is this still true?" request with canned answers.

Every client and model here is a fake; nothing reaches a network.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from axiom.extensions.builtins.program.model import validate_program
from axiom.extensions.builtins.program.skills import _asks as asks
from axiom.extensions.builtins.program.skills import _infer as infer
from axiom.extensions.builtins.program.skills import _work as work
from axiom.extensions.builtins.program.skills._work import WorkItem
from axiom.extensions.builtins.program.tests.conftest import GENERIC_PROGRAM

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
TRACKER = "example-org/program-tracker"
FIXTURE = Path(__file__).parent / "fixtures" / "link_inference_labelled.json"


def _raw():
    raw = copy.deepcopy(GENERIC_PROGRAM)
    raw["program"]["tracker"] = {"kind": "github", "host": "github.com", "repo": TRACKER}
    raw["people"][0]["accounts"] = {"github": "casey-gh"}
    raw["people"][1]["accounts"] = {"github": "dana-gh"}
    raw["schedule"][0]["tracker"] = {
        "title": "Calibration import pipeline",
        "labels": ["epic"],
        "done_when": "Calibration files import nightly without manual steps",
    }
    raw["schedule"][1]["issue"] = 43
    raw["schedule"][1]["tracker"] = {"title": "Operator dashboard redesign", "labels": []}
    raw["schedule"][2]["tracker"] = {"title": "Demo day", "labels": ["non-code"]}
    return raw


def _w(
    number,
    title="",
    *,
    kind="pr",
    state="merged",
    repo="example-org/svc",
    body="",
    author=None,
    branch=None,
    closes=(),
    updated="2026-11-28T00:00:00Z",
    done="2026-11-28T00:00:00Z",
):
    return WorkItem(
        repo=repo,
        kind=kind,
        number=number,
        state=state,
        url=f"https://github.com/{repo}/{'pull' if kind == 'pr' else 'issues'}/{number}",
        text=title + ("\n" + body if body else ""),
        updated_at=updated,
        done_at=done if state in ("merged", "closed") else None,
        author=author,
        branch=branch,
        closes=tuple(closes),
    )


def _by_kind(findings, kind):
    return {f["subject"]: f for f in findings if f.get("kind") == kind}


def _evidence_keys(item):
    return [f"{e['repo']}#{e['number']}" for e in (item.get("evidence") or {}).get("work", [])]


# ---------------------------------------------------------------------------
# 1. Deterministic cues
# ---------------------------------------------------------------------------


class TestDeterministicCues:
    def test_a_closing_reference_to_a_tracker_issue_is_an_explicit_link(self):
        raw = _raw()
        findings = work.roll_up(
            raw, [_w(1, "tidy", closes=(f"{TRACKER}#42",))], tracker_repo=TRACKER, now=NOW
        )
        assert _by_kind(findings, "unlinked_work") == {}
        assert _evidence_keys(raw["schedule"][0]) == ["example-org/svc#1"]

    def test_an_item_number_in_prose_names_the_item(self):
        cands = infer.score(
            _raw(), _w(2, "Wire the loader (program item 43)"), tracker_repo=TRACKER
        )
        assert cands[0].item == "i-two"
        assert "item_number" in {r["cue"] for r in cands[0].reasons}

    def test_a_branch_naming_the_item_is_a_cue(self):
        cands = infer.score(
            _raw(), _w(3, "wip", branch="feat/i-three-slides"), tracker_repo=TRACKER
        )
        assert cands[0].item == "i-three"
        assert "branch" in {r["cue"] for r in cands[0].reasons}

    def test_the_lane_repository_and_the_owner_are_weak_context(self):
        raw = _raw()
        raw["lanes"][0]["repos"] = ["example-org/svc"]
        cands = infer.score(
            raw, _w(4, "Calibration import retries", author="casey-gh"), tracker_repo=TRACKER
        )
        best = cands[0]
        assert best.item == "i-one"
        cues = {r["cue"] for r in best.reasons}
        assert {"lane_repo", "owner", "title_terms"} <= cues
        assert all(r["detail"] and isinstance(r["weight"], float) for r in best.reasons)

    def test_done_when_terms_are_a_cue(self):
        cands = infer.score(
            _raw(), _w(5, "Run nightly calibration file import"), tracker_repo=TRACKER
        )
        assert cands[0].item == "i-one"
        assert "done_when_terms" in {r["cue"] for r in cands[0].reasons}

    def test_context_alone_is_never_enough_to_apply(self):
        raw = _raw()
        raw["lanes"][0]["repos"] = ["example-org/svc"]
        raw["schedule"][0]["tracker"]["milestone"] = "Q4"
        cands = infer.score(
            raw,
            WorkItem(
                repo="example-org/svc",
                kind="pr",
                number=6,
                state="merged",
                text="bump deps",
                author="casey-gh",
                milestone="Q4",
            ),
            tracker_repo=TRACKER,
        )
        assert cands and cands[0].item == "i-one"
        assert not infer.appliable(cands)


# ---------------------------------------------------------------------------
# 1b. Apply or propose
# ---------------------------------------------------------------------------


class TestApplyOrPropose:
    def test_a_high_confidence_link_applies_under_apply_with_its_reasons(self):
        raw = _raw()
        findings = work.roll_up(
            raw,
            [_w(7, "Calibration import pipeline (program item 42)")],
            tracker_repo=TRACKER,
            now=NOW,
            mode="apply",
        )
        entry = raw["schedule"][0]["evidence"]["work"][0]
        assert entry["linked_by"] == "inferred"
        assert entry["confidence"] >= infer.APPLY_CONFIDENCE
        assert {r["cue"] for r in entry["reasons"]} >= {"item_number", "title_terms"}
        assert (
            _by_kind(findings, "unlinked_work") == {} and _by_kind(findings, "link_proposed") == {}
        )

    def test_the_same_link_is_only_proposed_under_propose(self):
        raw = _raw()
        findings = work.roll_up(
            raw,
            [_w(7, "Calibration import pipeline (program item 42)")],
            tracker_repo=TRACKER,
            now=NOW,
            mode="propose",
        )
        assert "evidence" not in raw["schedule"][0]
        got = _by_kind(findings, "link_proposed")["example-org/svc#7"]
        assert got["item"] == "i-one" and got["reasons"] == got["evidence"]

    def test_a_medium_link_is_a_proposal_even_under_apply(self):
        raw = _raw()
        findings = work.roll_up(
            raw, [_w(8, "Calibration import retries")], tracker_repo=TRACKER, now=NOW, mode="apply"
        )
        assert "evidence" not in raw["schedule"][0]
        assert _by_kind(findings, "link_proposed")["example-org/svc#8"]["item"] == "i-one"

    def test_a_rejected_link_is_neither_applied_nor_proposed(self):
        raw = _raw()
        raw["schedule"][0]["rejected_links"] = ["example-org/svc#7"]
        findings = work.roll_up(
            raw,
            [_w(7, "Calibration import pipeline (program item 42)")],
            tracker_repo=TRACKER,
            now=NOW,
            mode="apply",
        )
        assert "evidence" not in raw["schedule"][0]
        assert "example-org/svc#7" not in _by_kind(findings, "link_proposed")


# ---------------------------------------------------------------------------
# 1c. The model-backed matcher
# ---------------------------------------------------------------------------


class FakeModel:
    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def __call__(self, system, prompt):
        self.prompts.append(prompt)
        return (
            self.reply
            if not isinstance(self.reply, Exception)
            else (_ for _ in ()).throw(self.reply)
        )


class TestModelMatcher:
    def test_the_model_takes_only_what_the_cues_left_and_is_capped_to_a_proposal(self):
        model = FakeModel(
            json.dumps({"item": "i-two", "confidence": 0.95, "reason": "dashboard work"})
        )
        matcher = infer.ModelLinkMatcher(model)
        raw = _raw()
        findings = work.roll_up(
            raw,
            [
                _w(9, "Rework the operator screens"),
                _w(10, "Calibration import pipeline (program item 42)"),
            ],
            tracker_repo=TRACKER,
            now=NOW,
            mode="apply",
            matcher=matcher,
        )
        assert len(model.prompts) == 1 and "Rework the operator screens" in model.prompts[0]
        got = _by_kind(findings, "link_proposed")["example-org/svc#9"]
        assert got["item"] == "i-two" and got["source"] == "model"
        assert got["confidence"] <= infer.MODEL_ONLY_CAP < infer.APPLY_CONFIDENCE
        assert any(r["cue"] == "model" and "dashboard work" in r["detail"] for r in got["reasons"])
        assert "evidence" not in raw["schedule"][1]

    def test_the_prompt_carries_titles_not_bodies(self):
        model = FakeModel(json.dumps({"item": None, "confidence": 0, "reason": "none fit"}))
        infer.ModelLinkMatcher(model).match(
            _w(11, "Rework operator screens", body="SECRET-BODY-TEXT"), _raw()
        )
        assert "SECRET-BODY-TEXT" not in model.prompts[0]

    def test_a_model_that_fails_or_answers_nonsense_links_nothing(self):
        for reply in (
            RuntimeError("down"),
            "not json",
            json.dumps({"item": "no-such", "confidence": 0.9}),
        ):
            matcher = infer.ModelLinkMatcher(FakeModel(reply))
            findings = work.roll_up(
                _raw(),
                [_w(12, "Rework operator screens")],
                tracker_repo=TRACKER,
                now=NOW,
                mode="apply",
                matcher=matcher,
            )
            assert _by_kind(findings, "link_proposed") == {}
            assert "example-org/svc#12" in _by_kind(findings, "unlinked_work")

    def test_the_budget_and_the_cache_bound_the_calls(self):
        model = FakeModel(json.dumps({"item": "i-two", "confidence": 0.6, "reason": "r"}))
        cache: dict = {}
        matcher = infer.ModelLinkMatcher(model, max_calls=1, cache=cache)
        batch = [_w(13, "Rework operator screens"), _w(14, "Rework operator panels")]
        work.roll_up(_raw(), batch, tracker_repo=TRACKER, now=NOW, matcher=matcher)
        assert len(model.prompts) == 1
        again = infer.ModelLinkMatcher(model, max_calls=5, cache=cache)
        work.roll_up(_raw(), batch, tracker_repo=TRACKER, now=NOW, matcher=again)
        assert len(model.prompts) == 2  # #13 answered from the cache, #14 asked once

    def test_local_only_routes_the_matcher_local(self, monkeypatch):
        seen = {}

        class FakeGateway:
            def complete_with_tools(self, messages, system="", task="", routing_tier="any", **kw):
                seen["tier"] = routing_tier
                return type(
                    "R", (), {"text": json.dumps({"item": None, "confidence": 0}), "success": True}
                )()

        monkeypatch.setattr(infer, "_gateway", lambda: FakeGateway())
        monkeypatch.setattr(infer, "_workspace_local_only", lambda: False)
        assert infer.build_matcher({}) is None  # off unless declared
        assert infer.build_matcher({"link_inference": {"model": "off"}}) is None
        infer.build_matcher({"link_inference": {"model": "local"}}).match(
            _w(15, "operator x y"), _raw()
        )
        assert seen["tier"] == "export_controlled"
        infer.build_matcher({"link_inference": {"model": "any"}}).match(
            _w(16, "operator x y"), _raw()
        )
        assert seen["tier"] == "any"
        monkeypatch.setattr(infer, "_workspace_local_only", lambda: True)
        infer.build_matcher({"link_inference": {"model": "any"}}).match(
            _w(17, "operator x y"), _raw()
        )
        assert seen["tier"] == "export_controlled"  # a local-only workspace wins


# ---------------------------------------------------------------------------
# 2. Status from evidence
# ---------------------------------------------------------------------------


def _item(**over):
    base = {
        "id": "i-x",
        "label": "X",
        "owner": "@casey:example-org",
        "start": "2026-11-01",
        "end": "2026-11-20",
        "issue": 1,
    }
    return {**base, **over}


OPEN_PR = {
    "repo": "r",
    "kind": "pr",
    "number": 4,
    "state": "open",
    "url": "https://github.com/r/pull/4",
}
MERGED_PR = {
    "repo": "r",
    "kind": "pr",
    "number": 3,
    "state": "merged",
    "url": "https://github.com/r/pull/3",
    "at": "2026-11-06T00:00:00Z",
}
OPEN_ISSUE = {
    "repo": "r",
    "kind": "issue",
    "number": 1,
    "state": "open",
    "url": "https://github.com/r/issues/1",
}


class TestStatusFromEvidence:
    def test_an_open_linked_pull_request_is_in_progress(self):
        raw = {"schedule": [_item(evidence={"work": [OPEN_PR]})]}
        work.apply_evidence(raw, mode="apply", ts="t")
        item = raw["schedule"][0]
        assert item["delivery"] == "in_progress" and item["evidence_state"] == "evidence"
        assert OPEN_PR["url"] in item["progress_basis"]["delivery"]["evidence"]

    def test_open_pull_requests_are_rolled_up_and_abandoned_ones_are_not(self):
        raw = _raw()
        work.roll_up(
            raw,
            [
                _w(20, "x", state="open", body="program-tracker#42"),
                _w(21, "y", state="closed", body="program-tracker#42"),
            ],
            tracker_repo=TRACKER,
            now=NOW,
        )
        assert _evidence_keys(raw["schedule"][0]) == ["example-org/svc#20"]

    def test_merges_alone_never_make_an_item_done(self):
        raw = {"schedule": [_item(evidence={"work": [MERGED_PR]})]}
        work.apply_evidence(raw, mode="apply", ts="t")
        assert raw["schedule"][0]["delivery"] == "in_progress"

    def test_a_closed_tracker_issue_is_a_done_proposal_and_an_owner_ask_not_a_write(self):
        raw = {
            "schedule": [
                _item(
                    pct=60,
                    tracker={"state": "closed", "done_when": "it ships"},
                    evidence={"work": [MERGED_PR]},
                )
            ]
        }
        findings = work.apply_evidence(raw, mode="apply", ts="t")
        item = raw["schedule"][0]
        assert item["delivery"] == "in_progress" and item["pct"] == 60
        done = [
            f for f in findings if f["kind"] == "progress_proposal" and f["field"] == "delivery"
        ]
        assert done and done[0]["proposed"] == "done" and "confirm" in done[0]["detail"]
        assert not [f for f in findings if f["kind"] == "date_proposal"]  # not done yet

    def test_a_persons_confirmation_is_done_and_dates_are_only_proposed(self):
        confirmed = {"value": "done", "by": "@casey:example-org", "at": "2026-11-10T00:00:00Z"}
        raw = {
            "schedule": [
                _item(pct=60, delivery_confirmed=confirmed, evidence={"work": [MERGED_PR]})
            ]
        }
        findings = work.apply_evidence(raw, mode="apply", ts="t")
        item = raw["schedule"][0]
        assert item["delivery"] == "done" and item["pct"] == 100
        assert "confirmed by @casey:example-org" in item["progress_basis"]["delivery"]["basis"]
        assert item["end"] == "2026-11-20"
        assert [(f["field"], f["proposed"]) for f in findings if f["kind"] == "date_proposal"] == [
            ("end", "2026-11-10")
        ]

    def test_not_started_and_no_evidence_stay_distinct(self):
        raw = {"schedule": [_item(id="a", evidence={"work": [OPEN_ISSUE]}), _item(id="b")]}
        work.apply_evidence(raw, mode="apply", ts="t")
        a, b = raw["schedule"]
        assert a["delivery"] == "not_started" and a["evidence_state"] == "evidence"
        assert "delivery" not in b and b["evidence_state"] == "no_evidence"

    def test_a_non_code_item_needs_its_owners_word(self):
        raw = {
            "program": {"non_code_labels": ["paperwork"]},
            "schedule": [
                _item(id="a", tracker={"labels": ["non-code"]}),
                _item(id="b", tracker={"labels": ["paperwork"]}),
            ],
        }
        work.apply_evidence(raw, mode="apply", ts="t")
        assert [i["evidence_state"] for i in raw["schedule"]] == ["owner_word", "owner_word"]

    def test_the_evidence_state_is_a_closed_vocabulary(self):
        raw = copy.deepcopy(GENERIC_PROGRAM)
        raw["schedule"][0]["evidence_state"] = "maybe"
        assert any("evidence_state" in e for e in validate_program(raw))


# ---------------------------------------------------------------------------
# 3. The owner ask
# ---------------------------------------------------------------------------


class TestOwnerAsk:
    def _stale_raw(self):
        raw = _raw()
        for item in raw["schedule"][:3]:
            item["tracker"]["updated_at"] = "2026-10-01T00:00:00Z"
            item["evidence_state"] = "no_evidence"
        raw["schedule"][2]["evidence_state"] = "owner_word"
        raw["schedule"][1]["tracker"]["updated_at"] = "2026-11-25T00:00:00Z"  # fresh
        return raw

    def test_a_stale_item_with_no_evidence_gets_a_structured_ask(self):
        got = {a["item"]: a for a in asks.owner_asks(self._stale_raw(), now=NOW)}
        assert set(got) == {"i-one", "i-three"}
        ask = got["i-one"]
        assert ask["schema"] == asks.OWNER_ASK_SCHEMA_ID and ask["kind"] == "still_true"
        assert ask["owner"] == "@casey:example-org" and ask["issue"] == 42
        assert "still true" in ask["question"].lower()
        assert {a["id"] for a in ask["answers"]} >= {
            "still_true",
            "in_progress",
            "done",
            "not_started",
            "drop",
        }
        assert ask["free_text"] is True
        done = next(a for a in ask["answers"] if a["id"] == "done")
        assert done["sets"] == {"delivery": "done"}

    def test_a_non_code_item_ask_says_it_needs_the_owners_word(self):
        got = {a["item"]: a for a in asks.owner_asks(self._stale_raw(), now=NOW)}
        assert (
            "no code" in got["i-three"]["question"].lower()
            or "your word" in got["i-three"]["question"].lower()
        )

    def test_every_ask_matches_its_schema(self):
        jsonschema = pytest.importorskip("jsonschema")
        for ask in asks.owner_asks(self._stale_raw(), now=NOW):
            jsonschema.validate(ask, asks.OWNER_ASK_SCHEMA)

    def test_the_id_is_stable_across_cycles(self):
        first = [a["id"] for a in asks.owner_asks(self._stale_raw(), now=NOW)]
        later = [
            a["id"]
            for a in asks.owner_asks(self._stale_raw(), now=datetime(2026, 12, 2, tzinfo=UTC))
        ]
        assert first == later

    def test_confirmed_or_fresh_items_are_not_asked(self):
        raw = self._stale_raw()
        raw["schedule"][0]["delivery_confirmed"] = {
            "value": "done",
            "by": "@casey:example-org",
            "at": "2026-11-01T00:00:00Z",
        }
        raw["program"]["owner_ask_after_days"] = 90
        assert asks.owner_asks(raw, now=NOW) == []

    def test_merged_work_with_a_done_when_asks_whether_it_is_met(self):
        raw = _raw()
        raw["schedule"][0]["delivery"] = "in_progress"
        raw["schedule"][0]["tracker"]["state"] = "closed"
        got = [a for a in asks.owner_asks(raw, now=NOW) if a["kind"] == "done_check"]
        assert got and got[0]["item"] == "i-one"
        assert "Calibration files import nightly" in got[0]["question"]

    def test_asks_reach_the_findings(self):
        raw = self._stale_raw()
        findings = asks.ask_findings(raw, now=NOW)
        assert {f["subject"] for f in findings} == {"i-one", "i-three"}
        assert all(
            f["kind"] == "owner_ask" and f["request"]["item"] == f["subject"] for f in findings
        )
        assert "owner_ask" in work.WORK_FINDING_KINDS


# ---------------------------------------------------------------------------
# The labelled set: precision and recall of the deterministic part
# ---------------------------------------------------------------------------


def _fixture_program(fx):
    raw = {
        "program": {
            "tracker": {"kind": "github", "host": "github.com", "repo": fx["tracker_repo"]}
        },
        "lanes": [
            {"id": lane, "name": lane, "repos": repos} for lane, repos in fx["lane_repos"].items()
        ],
        "people": [],
        "schedule": [
            {
                "id": f"t-{i['n']}",
                "label": i["title"],
                "issue": i["n"],
                "lane": i.get("lane"),
                "tracker": {"title": i["title"], "labels": i["labels"], "repos": i["repos"]},
            }
            for i in fx["items"]
        ],
    }
    return raw


def _fixture_work(fx):
    return [
        WorkItem(repo=p["repo"], kind="pr", number=p["number"], state=p["state"], text=p["title"])
        for p in fx["prs"]
    ]


class TestLabelledSet:
    """A trimmed, public-safe copy of a hand-made labelled set: issue and pull
    request titles only, names and deployments replaced. The floors are the
    measured values, so a change that loses accuracy fails here."""

    def test_the_deterministic_part_meets_its_floors(self):
        fx = json.loads(FIXTURE.read_text())
        raw = _fixture_program(fx)
        gold = {(g["work"], f"t-{g['item']}") for g in fx["gold"]}
        metrics = infer.evaluate(raw, _fixture_work(fx), gold, tracker_repo=fx["tracker_repo"])
        applied = metrics["applied"]
        assert applied["predicted"] - applied["correct"] <= fx["floors"]["applied_wrong_max"], (
            metrics
        )
        assert metrics["proposed"]["precision"] >= fx["floors"]["proposed_precision"], metrics
        assert metrics["proposed"]["recall"] >= fx["floors"]["proposed_recall"], metrics


# ---------------------------------------------------------------------------
# A person's word, and the change log
# ---------------------------------------------------------------------------


class TestPersonConfirmsAndTheLog:
    def test_a_person_setting_delivery_is_recorded_as_their_confirmation(self, tmp_path):
        import logging

        from axiom.extensions.builtins.program.skills import _changelog as cl
        from axiom.extensions.builtins.program.skills import items
        from axiom.infra.principal import PrincipalContext
        from axiom.infra.skills import SkillContext, SkillRegistry

        state = tmp_path / "state"
        (state / "program").mkdir(parents=True)
        (state / "program" / "data.json").write_text(json.dumps(GENERIC_PROGRAM), encoding="utf-8")
        ctx = SkillContext(
            registry=SkillRegistry(),
            state_dir=state,
            logger=logging.getLogger("t"),
            user_prompt=None,
            surface="cli",
            principal=PrincipalContext(handle="@casey:example-org", posture="open", assured=False),
        )
        r = items.edit(
            {"id": "i-one", "delivery": "done", "note": "Done-when met at the review"}, ctx
        )
        assert r.ok, r.errors
        item = r.value["item"]
        assert item["delivery"] == "done"
        assert item["delivery_confirmed"]["by"] == "@casey:example-org"
        assert item["delivery_confirmed"]["value"] == "done"
        log = cl.read_changelog(state / "program" / "changelog.jsonl")
        change = next(c for c in log if c["kind"] == "delivery_changed")
        assert "confirmed by @casey:example-org" in change["evidence"]["basis"]
        bad = items.edit({"id": "i-one", "delivery": "shipped"}, ctx)
        assert not bad.ok

    def test_an_applied_link_is_logged_with_its_confidence_and_reasons(self):
        from axiom.extensions.builtins.program.model import ProgramData
        from axiom.extensions.builtins.program.skills import _changelog as cl
        from axiom.extensions.builtins.program.skills import sync

        before = _raw()
        after = _raw()
        work.roll_up(
            after,
            [_w(7, "Calibration import pipeline (program item 42)")],
            tracker_repo=TRACKER,
            now=NOW,
            mode="apply",
        )
        changes = cl.diff_snapshots(
            cl.snapshot_of(ProgramData(raw=before)), cl.snapshot_of(ProgramData(raw=after))
        )
        linked = [c for c in changes if c["kind"] == "link_inferred"]
        assert [(c["subject"], c["new"]) for c in linked] == [("i-one", "example-org/svc#7")]
        cite = sync._evidence_citation(ProgramData(raw=after), linked[0])
        assert cite["links"] == ["https://github.com/example-org/svc/pull/7"]
        assert "confidence" in cite["basis"] and "item_number" in cite["basis"]

    def test_an_old_snapshot_without_links_logs_nothing_new(self):
        from axiom.extensions.builtins.program.model import ProgramData
        from axiom.extensions.builtins.program.skills import _changelog as cl

        snap = cl.snapshot_of(ProgramData(raw=_raw()))
        for entry in snap["items"].values():
            entry.pop("inferred_links", None)
        assert cl.diff_snapshots(snap, cl.snapshot_of(ProgramData(raw=_raw()))) == []
