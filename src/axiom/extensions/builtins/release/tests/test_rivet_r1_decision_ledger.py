# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""RIVET measures itself (R1, #2390): one record per lander decision, and the numbers from them.

Nobody could say how long a ready pull request takes to reach main, why pull requests are
held, or how often a landing is reverted. The lander now writes one append-only record per
decision at one place in its pass, and one pure function turns a list of records into those
three numbers.

Acceptance rows, one test or more each:

- R1-A1  a record is plain data with a schema number and survives a round trip
- R1-A2  a lander outcome becomes a decision (land, hold, fix, rerun, close) with a reason code
- R1-A3  one pass appends one record per outcome, with when the pull request became ready
- R1-A4  a hold is written when it starts or changes, never once per pass
- R1-A5  recording never fails or changes a landing
- R1-A6  ``land --act`` records, through the actor
- R1-A7  ready-to-main time (median, p90), holds by reason and revert rate come from records
- R1-A8  ``axi release ledger`` prints those numbers and changes nothing
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.release import cli
from axiom.extensions.builtins.release import skills as release_skills
from axiom.extensions.builtins.release.lander import decisions as D
from axiom.extensions.builtins.release.lander.actor import ActorOutcome, ActorResult
from axiom.extensions.builtins.release.lander.model import OpenPull
from axiom.extensions.builtins.release.lander.owner_hold import HELD_FOR_OWNER_REVIEW
from axiom.infra.skills import SkillContext, SkillRegistry

REPO = "example/repo"
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
HEAD = "a" * 40


@pytest.fixture(autouse=True)
def _no_ambient_database(monkeypatch):
    monkeypatch.delenv("AXIOM_DB_URL", raising=False)


def _pull(number: int = 7, **fields) -> OpenPull:
    base = {
        "number": number,
        "title": "a change",
        "head_sha": HEAD,
        "head_ref": f"feat/{number}",
        "author": "someone",
        "created_at": NOW - timedelta(hours=30),
        "checks": "passing",
    }
    base.update(fields)
    return OpenPull(**base)


def _record(decision: str, pr: int, *, at: datetime = NOW, **fields) -> D.DecisionRecord:
    base = {
        "repo": REPO,
        "pr": pr,
        "head_sha": HEAD,
        "decision": decision,
        "reason_code": "",
        "decided_at": at.isoformat(),
    }
    base.update(fields)
    return D.DecisionRecord(**base)


def _landed(pr: int, hours: float, *, at: datetime = NOW) -> D.DecisionRecord:
    return _record("land", pr, at=at, ready_at=(at - timedelta(hours=hours)).isoformat())


# --- R1-A1 ----------------------------------------------------------------


def test_r1_a1_a_record_is_plain_data_with_a_schema_number_and_round_trips():
    record = _record(
        "hold",
        7,
        reason_code="review-pending",
        reason="waiting on a reviewer",
        status="waiting",
        steps=("diagnose", "hold"),
        ready_at=(NOW - timedelta(hours=2)).isoformat(),
    )
    row = record.to_dict()
    assert row["schema"] == D.SCHEMA == 1
    assert json.loads(json.dumps(row)) == row
    assert D.DecisionRecord.from_dict(row) == record


def test_r1_a1_an_unknown_field_from_a_newer_writer_is_ignored_not_fatal():
    row = _record("land", 7).to_dict() | {"added_later": 1}
    assert D.DecisionRecord.from_dict(row).pr == 7


def test_r1_a1_the_cost_fields_exist_and_are_empty_until_something_fills_them():
    row = _record("land", 7).to_dict()
    assert row["run_minutes"] is None and row["cost_usd"] is None


# --- R1-A2 ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "reason", "steps", "decision", "code"),
    [
        ("landed", "", ("diagnose", "verify", "land"), "land", ""),
        ("landed", "closed", ("apply", "close"), "close", "superseded"),
        ("applied", "failing", ("apply", "verify"), "fix", ""),
        ("verified", "passing", ("apply", "verify"), "fix", ""),
        ("repaired", "pin on feat/7", ("drift", "repair"), "fix", "base-drift"),
        ("updated", "next to land", ("diagnose", "update"), "rerun", "update-branch"),
        ("ci-started", "ci never ran: closed and reopened", ("ci-never-ran", "start"), "rerun", "ci-start"),
        ("rebased", "key landed on main", ("drift",), "rerun", "base-drift"),
        ("held", f"{HELD_FOR_OWNER_REVIEW}: label", ("hold",), "hold", "owner-review"),
        ("waiting", "waiting on a reviewer", ("diagnose", "hold"), "hold", "review-pending"),
        ("waiting", "changes requested by a reviewer", ("diagnose", "hold"), "hold", "changes-requested"),
        ("waiting", "behind: waits for #3 to land", ("diagnose", "behind"), "hold", "behind-base"),
        ("waiting", "handoff", ("diagnose", "handoff"), "hold", "fixer-handoff"),
        ("waiting", "repair", ("diagnose", "propose"), "hold", "awaiting-approval"),
        ("waiting", "cancelled checks: queued", ("diagnose", "cancelled"), "hold", "cancelled-checks"),
        ("waiting", "waiting on #4 (key)", ("drift",), "hold", "base-drift"),
        ("verified", "pending", ("diagnose", "verify"), "hold", "checks-not-green"),
        ("verified", "tests not run: a required check has no run", ("diagnose", "verify"), "hold", "tests-not-run"),
        ("skipped", "tests not run: Lint; mark it ready", ("tests-not-run",), "hold", "tests-not-run"),
        ("skipped", "budget-stop: only release pull requests land", ("budget",), "hold", "budget"),
        ("skipped", "foreign-claim:other", ("skip",), "hold", "foreign-claim"),
        ("skipped", "ci never ran: a draft", ("ci-never-ran",), "hold", "ci-never-ran"),
        ("escalated", "protected:migrations", ("diagnose", "hold"), "hold", "protected-path"),
        ("escalated", "draft", ("diagnose", "hold"), "hold", "draft"),
        ("escalated", "conflict", ("diagnose", "hold"), "hold", "merge-conflict"),
        ("escalated", "round cap", (), "hold", "round-cap"),
        ("escalated", "budget-warn: no blind re-run; fix the cause", ("budget",), "hold", "budget"),
        ("escalated", "something nobody has named yet", ("escalate",), "hold", "needs-person"),
        ("invalidated", "head moved", ("invalidated",), "hold", "head-moved"),
        ("expired", "approval ttl", (), "hold", "approval-expired"),
        ("rejected", "rejected", (), "hold", "rejected"),
        ("claim-expired", "rivet:claimed", ("claim-expired",), "hold", "claim-expired"),
    ],
)
def test_r1_a2_an_outcome_becomes_a_decision_with_a_reason_code(status, reason, steps, decision, code):
    assert D.decision_for(status, reason, steps) == (decision, code)


def test_r1_a2_every_decision_named_is_in_the_closed_set():
    assert set(D.DECISIONS) == {"land", "hold", "fix", "rerun", "revert", "close", "stop", "go"}
    assert D.decision_for("a-status-added-later", "", ())[0] == "hold"


# --- R1-A3 ----------------------------------------------------------------


def test_r1_a3_one_pass_appends_one_record_per_outcome(tmp_path):
    ready = NOW - timedelta(hours=3)
    pulls = [_pull(7, ready_at=ready), _pull(8, ci_attempts=2)]
    result = ActorResult(
        outcomes=[
            ActorOutcome(7, "landed", "", "act-1", HEAD, ("diagnose", "verify", "land")),
            ActorOutcome(8, "waiting", "waiting on a reviewer", "", HEAD, ("diagnose", "hold")),
        ]
    )
    written = D.record_pass(tmp_path, REPO, pulls, result, now=NOW, environ={"GITHUB_RUN_ID": "991"}, land_method="merge")
    assert written == 2

    rows = [r for r in D.JsonlDecisionLedger(tmp_path).records() if r.pr != D.PASS]
    assert [(r.repo, r.pr, r.decision, r.reason_code) for r in rows] == [
        (REPO, 7, "land", ""),
        (REPO, 8, "hold", "review-pending"),
    ]
    land, hold = rows
    assert land.head_sha == HEAD and land.decided_at == NOW.isoformat()
    assert land.ready_at == ready.isoformat()
    assert land.status == "landed" and land.steps == ("diagnose", "verify", "land")
    assert land.action_id == "act-1" and land.source_run == "991" and land.land_method == "merge"
    assert land.author == "someone" and land.base_ref == "main"
    # Never a draft: it was ready when it was opened.
    assert hold.ready_at == (NOW - timedelta(hours=30)).isoformat()
    assert hold.reason == "waiting on a reviewer" and hold.ci_attempts == 2
    assert D.ledger_path(tmp_path).name == "decisions.jsonl"
    assert D.ledger_path(tmp_path).parent == tmp_path / "agents" / "rivet"


def test_r1_a3_a_draft_has_no_ready_time(tmp_path):
    result = ActorResult(outcomes=[ActorOutcome(7, "skipped", "tests not run: Lint", "", HEAD, ("tests-not-run",))])
    D.record_pass(tmp_path, REPO, [_pull(7, draft=True)], result, now=NOW)
    assert [r for r in D.JsonlDecisionLedger(tmp_path).records() if r.pr][0].ready_at is None


def test_r1_a3_the_ledger_is_append_only_and_can_be_read_for_one_repo(tmp_path):
    ledger = D.JsonlDecisionLedger(tmp_path)
    ledger.append([_record("land", 1)])
    ledger.append([_record("land", 2, repo="example/other")])
    assert [r.pr for r in ledger.records()] == [1, 2]
    assert [r.pr for r in ledger.records(REPO)] == [1]
    assert len(D.ledger_path(tmp_path).read_text(encoding="utf-8").splitlines()) == 2


def test_r1_a3_a_damaged_line_is_skipped_and_the_rest_is_read(tmp_path):
    ledger = D.JsonlDecisionLedger(tmp_path)
    ledger.append([_record("land", 1)])
    with D.ledger_path(tmp_path).open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
    ledger.append([_record("land", 2)])
    assert [r.pr for r in ledger.records()] == [1, 2]


# --- R1-A4 ----------------------------------------------------------------


def test_r1_a4_a_hold_is_written_when_it_starts_or_changes_never_once_per_pass(tmp_path):
    waiting = ActorResult(outcomes=[ActorOutcome(8, "waiting", "waiting on a reviewer", "", HEAD, ("hold",))])
    assert D.record_pass(tmp_path, REPO, [_pull(8)], waiting, now=NOW) == 1
    assert D.record_pass(tmp_path, REPO, [_pull(8)], waiting, now=NOW + timedelta(hours=1)) == 0

    changed = ActorResult(outcomes=[ActorOutcome(8, "escalated", "conflict", "", HEAD, ("hold",))])
    assert D.record_pass(tmp_path, REPO, [_pull(8)], changed, now=NOW + timedelta(hours=2)) == 1

    new_head = ActorResult(outcomes=[ActorOutcome(8, "escalated", "conflict", "", "b" * 40, ("hold",))])
    assert D.record_pass(tmp_path, REPO, [_pull(8)], new_head, now=NOW + timedelta(hours=3)) == 1

    rows = [r for r in D.JsonlDecisionLedger(tmp_path).records() if r.pr]
    assert [r.reason_code for r in rows] == ["review-pending", "merge-conflict", "merge-conflict"]
    assert rows[0].decided_at == NOW.isoformat()


def test_r1_a4_an_action_is_always_written_even_when_it_repeats(tmp_path):
    rerun = ActorResult(outcomes=[ActorOutcome(8, "updated", "next to land", "", HEAD, ("update",))])
    assert D.record_pass(tmp_path, REPO, [_pull(8)], rerun, now=NOW) == 1
    assert D.record_pass(tmp_path, REPO, [_pull(8)], rerun, now=NOW + timedelta(hours=1)) == 1


# --- R1-A5 ----------------------------------------------------------------


class _BrokenWriter:
    def records(self, repo=None):
        raise OSError("the store is away")

    def append(self, records):
        raise OSError("the store is away")


def test_r1_a5_a_store_that_fails_never_fails_the_pass(tmp_path):
    result = ActorResult(outcomes=[ActorOutcome(7, "landed", "", "", HEAD, ("land",))])
    assert D.record_pass(tmp_path, REPO, [_pull(7)], result, now=NOW, writer=_BrokenWriter()) == 0


def test_r1_a5_a_stopped_pass_writes_no_pull_request_decision_only_its_stop(tmp_path):
    # R1-C1 (test_rivet_r1_measures_itself): the stop itself is a pass record under PASS.
    assert D.record_pass(tmp_path, REPO, [], ActorResult(stopped="kill-switch"), now=NOW) == 0
    rows = D.JsonlDecisionLedger(tmp_path).records()
    assert [(r.pr, r.decision) for r in rows] == [(D.PASS, "stop")]


# --- R1-A6 ----------------------------------------------------------------


def test_r1_a6_land_act_records_its_decisions_through_the_actor(tmp_path, monkeypatch, capsys):
    """The actor is the one place that records, so `land --act` and the shared action both do."""
    from axiom.extensions.builtins.release.lander import actor
    from axiom.extensions.builtins.release.lander import skill as lander_skill

    @D.records_decisions
    def fake_actor(pulls, **kwargs):
        return ActorResult(
            outcomes=[ActorOutcome(pulls[0].number, "landed", "", "act-1", pulls[0].head_sha, ("verify", "land"))]
        )

    monkeypatch.setattr(actor, "run_actor", fake_actor)
    monkeypatch.delenv("AXIOM_LANDER_KILL", raising=False)
    ctx = SkillContext(registry=SkillRegistry(), state_dir=tmp_path, logger=logging.getLogger("t"))
    pulls = [{"number": 7, "title": "a change", "head_sha": HEAD, "head_ref": "feat/7", "checks": "passing"}]
    result = lander_skill.land({"repo": REPO, "pulls": pulls, "act": True, "no_ci_lint": True}, ctx)
    capsys.readouterr()
    assert result.ok
    rows = [r for r in D.JsonlDecisionLedger(tmp_path).records(REPO) if r.pr]
    assert [(r.pr, r.decision) for r in rows] == [(7, "land")]


# --- R1-A7 ----------------------------------------------------------------


def test_r1_a7_ready_to_main_is_the_median_and_the_p90_of_landings():
    hours = [1, 2, 3, 4, 5, 6, 7, 8, 9, 100]
    numbers = D.summarize([_landed(pr, h) for pr, h in enumerate(hours, start=1)])
    assert numbers["lands"] == 10
    assert numbers["time_to_main_seconds"] == {"count": 10, "median": 5.5 * 3600, "p90": 9 * 3600}


def test_r1_a7_one_landing_is_its_own_median_and_p90():
    assert D.summarize([_landed(1, 2)])["time_to_main_seconds"] == {"count": 1, "median": 7200.0, "p90": 7200.0}


def test_r1_a7_a_landing_with_no_ready_time_counts_as_landed_but_not_in_the_time():
    numbers = D.summarize([_landed(1, 2), _record("land", 2)])
    assert numbers["lands"] == 2 and numbers["time_to_main_seconds"]["count"] == 1


def test_r1_a7_no_landings_gives_no_time_and_no_rate():
    numbers = D.summarize([])
    assert numbers["records"] == 0 and numbers["lands"] == 0
    assert numbers["time_to_main_seconds"] == {"count": 0, "median": None, "p90": None}
    assert numbers["revert_rate"] is None and numbers["holds_by_reason"] == {}
    assert numbers["window"] == {"first": None, "last": None}


def test_r1_a7_holds_are_counted_by_reason_as_pull_requests_not_as_passes():
    records = [
        _record("hold", 1, reason_code="review-pending"),
        _record("hold", 1, reason_code="review-pending", at=NOW + timedelta(hours=1), head_sha="b" * 40),
        _record("hold", 2, reason_code="review-pending"),
        _record("hold", 2, reason_code="merge-conflict", at=NOW + timedelta(hours=2)),
        _record("hold", 3, reason_code="owner-review"),
    ]
    numbers = D.summarize(records)
    assert numbers["holds_by_reason"] == {"review-pending": 2, "merge-conflict": 1, "owner-review": 1}
    assert list(numbers["holds_by_reason"]) == ["review-pending", "merge-conflict", "owner-review"]
    assert numbers["held_pulls"] == 3


def test_r1_a7_revert_rate_is_reverted_landings_over_landings():
    records = [_landed(pr, 1) for pr in (1, 2, 3, 4)]
    records.append(_record("revert", 2, at=NOW + timedelta(hours=5), reason_code="broke-main"))
    # A second revert record for the same landing is the same revert.
    records.append(_record("revert", 2, at=NOW + timedelta(hours=6), reason_code="broke-main"))
    # A revert of something the ledger never saw land is counted, but not in the rate.
    records.append(_record("revert", 99, at=NOW + timedelta(hours=7)))
    numbers = D.summarize(records)
    assert numbers["reverts"] == 2 and numbers["reverted_lands"] == 1
    assert numbers["revert_rate"] == 0.25


def test_r1_a7_fixes_and_reruns_are_counted_and_the_window_is_named():
    records = [
        _record("fix", 1, at=NOW),
        _record("rerun", 1, at=NOW + timedelta(hours=1)),
        _record("rerun", 2, at=NOW + timedelta(hours=2)),
        _record("close", 3, at=NOW + timedelta(hours=3)),
    ]
    numbers = D.summarize(records)
    assert (numbers["fixes"], numbers["reruns"], numbers["closes"]) == (1, 2, 1)
    assert numbers["window"] == {"first": NOW.isoformat(), "last": (NOW + timedelta(hours=3)).isoformat()}


def test_r1_a7_the_numbers_can_be_for_one_repo_and_one_window():
    records = [
        _landed(1, 1, at=NOW - timedelta(days=30)),
        _landed(2, 3),
        _record("land", 3, repo="example/other", ready_at=(NOW - timedelta(hours=9)).isoformat()),
    ]
    numbers = D.summarize(records, repo=REPO, since=NOW - timedelta(days=14))
    assert numbers["repo"] == REPO and numbers["lands"] == 1
    assert numbers["time_to_main_seconds"]["median"] == 3 * 3600
    assert D.summarize(records)["lands"] == 3


def test_r1_a7_the_same_landing_recorded_twice_is_one_landing():
    numbers = D.summarize([_landed(1, 2), _landed(1, 4, at=NOW + timedelta(hours=2))])
    assert numbers["lands"] == 1 and numbers["time_to_main_seconds"]["median"] == 7200.0


# --- R1-A8 ----------------------------------------------------------------


@pytest.fixture
def registry() -> SkillRegistry:
    reg = SkillRegistry()
    release_skills.bind(reg)
    return reg


def _ctx(registry, tmp_path) -> SkillContext:
    return SkillContext(registry=registry, state_dir=tmp_path, logger=logging.getLogger("t"))


def test_r1_a8_the_verb_prints_the_numbers_for_a_repo(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    ledger = D.JsonlDecisionLedger(tmp_path)
    ledger.append([_landed(1, 2), _landed(2, 4), _record("hold", 3, reason_code="review-pending")])
    ledger.append([_record("revert", 2, at=NOW + timedelta(hours=1))])
    before = D.ledger_path(tmp_path).read_bytes()

    assert cli.main(["ledger", "--repo", REPO]) == 0
    out = capsys.readouterr().out
    assert REPO in out
    assert "median 3h 0m" in out and "p90 4h 0m" in out
    assert "review-pending: 1" in out
    assert "1 of 2" in out and "50%" in out
    assert D.ledger_path(tmp_path).read_bytes() == before


def test_r1_a8_json_is_the_numbers_themselves(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    D.JsonlDecisionLedger(tmp_path).append([_landed(1, 2)])
    assert cli.main(["ledger", "--repo", REPO, "--format", "json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["time_to_main_seconds"]["median"] == 7200.0 and "text" not in shown


def test_r1_a8_an_empty_ledger_says_so_and_where_it_looked(registry, tmp_path, capsys):
    result = release_skills.ledger({"repo": REPO}, _ctx(registry, tmp_path))
    text = result.value["text"]
    assert result.ok and result.value["records"] == 0
    assert "no decisions recorded" in text.lower() and "decisions.jsonl" in text
    assert not D.ledger_path(tmp_path).exists()


def test_r1_a8_days_narrows_the_window(registry, tmp_path):
    old = datetime.now(UTC) - timedelta(days=40)
    D.JsonlDecisionLedger(tmp_path).append([_landed(1, 2, at=old), _landed(2, 2, at=datetime.now(UTC))])
    result = release_skills.ledger({"repo": REPO, "days": 14}, _ctx(registry, tmp_path))
    assert result.value["lands"] == 1


def test_r1_a8_the_skill_itself_writes_nothing_to_stdout(registry, tmp_path, capsys):
    """It is an MCP tool: stdout there is the protocol stream. The CLI prints the text."""
    D.JsonlDecisionLedger(tmp_path).append([_landed(1, 2)])
    result = release_skills.ledger({"repo": REPO}, _ctx(registry, tmp_path))
    assert capsys.readouterr().out == ""
    assert "median 2h 0m" in result.value["text"]


def test_r1_a8_the_verb_is_a_read_on_cli_and_mcp(registry):
    spec = registry.spec("release.ledger")
    assert spec.effective_risk == "read" and spec.side_effects is False and spec.idempotent is True
    assert set(spec.surfaces) == {"cli", "mcp", "agent_tool"}
    assert set(spec.inputs) == {"repo", "days", "format"}


def test_r1_a8_the_cli_knows_the_verb_and_needs_no_checkout():
    args = cli.build_parser().parse_args(["ledger", "--repo", REPO, "--days", "14", "--format", "json"])
    assert (args.verb, args.repo, args.days, args.format) == ("ledger", REPO, 14, "json")
    assert "ledger" in cli._NON_REPO_VERBS
