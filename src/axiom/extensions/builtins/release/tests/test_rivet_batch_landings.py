# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Batch landings: wait for main's run, then land everything ready in one pass (#2366).

A merge that arrives while main's run is still going only replaces the run waiting behind
it, so the heads in between never get a result. With ``[batch_landing] enabled = true`` a
green pull request waits while main's head run is young, and the pass that follows lands
every ready pull request back to back.

Acceptance rows:

BL-1   off (the default) decides "land" whatever main is doing
BL-2   main's head run is running and young: hold, reason code ``batch-wait``, and the
       reason says when the wait ends at the latest
BL-3   the same, but as many pull requests wait as ``max_waiting``: land them all
BL-4   the same, but one has been ready ``max_wait_minutes``: land them all
BL-5   main's head run is older than ``main_run_minutes``: land
BL-6   main is green, or has no conclusive run: land every ready pull request, in order
BL-7   main is red: this rule holds nothing (the red-main rule already decided)
BL-8   main's state is unknown or was not read: land, as before
BL-9   no run has registered for a head RIVET landed a moment ago: hold; later, land
BL-10  nothing is ready: nothing is held
BL-11  the config: off by default, read from ``[batch_landing]``, bad values refused,
       and on in this repository's own config
BL-12  the actor: a hold lands nothing and gives each ready pull request the reason; a
       pull request held for its owner keeps its own reason and is not counted
BL-13  the actor: a land decision lands every ready pull request in the one pass
BL-14  the decision ledger records the hold as ``batch-wait``
BL-15  the skill hands the actor a window read from main's state, only when enabled,
       and a forge that cannot be read lands as before
BL-16  the note on a ready pull request says it is waiting for main's run
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.release.ci_health.client import CIClientError
from axiom.extensions.builtins.release.ci_health.main_state import (
    GREEN,
    NO_CONCLUSIVE_RUN,
    RED,
    RUNNING,
    UNKNOWN,
    MainState,
)
from axiom.extensions.builtins.release.fixes import Diagnosis, Fix
from axiom.extensions.builtins.release.lander import batching, verdict
from axiom.extensions.builtins.release.lander import skill as lander_skill
from axiom.extensions.builtins.release.lander.actor import run_actor
from axiom.extensions.builtins.release.lander.batching import BATCH_WAIT, BatchPolicy, Waiting, decide
from axiom.extensions.builtins.release.lander.config import LanderConfig, parse_config
from axiom.extensions.builtins.release.lander.decisions import JsonlDecisionLedger, decision_for
from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused
from axiom.extensions.builtins.release.lander.model import OpenPull
from axiom.extensions.builtins.release.release_lock import NullLockForge
from axiom.infra.orchestrator.approval import ApprovalGate
from axiom.infra.orchestrator.approval_store import InMemoryActionStore
from axiom.infra.skills import SkillContext, SkillRegistry

REPO = "owner/name"
HEAD = "c" * 40
MAIN = "a" * 40
NOW = datetime(2026, 11, 10, 21, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[6]
RAW = 'mode = "warn"\n[raci]\napprovers = ["@ada:local"]\nauto_allowed = ["merge"]\n'
ON = BatchPolicy(enabled=True)


def _main(state: str, age: int = 0, run_id: int = 9) -> MainState:
    return MainState("main", MAIN, state, age_minutes=age, run_id=run_id)


def _waiting(*numbers: int, minutes: int = 10) -> list[Waiting]:
    return [Waiting(n, NOW - timedelta(minutes=minutes)) for n in numbers]


# -- the decision (pure) -----------------------------------------------------------


def test_bl_0_the_states_it_reads_are_main_states_own():
    assert (batching.RUNNING, batching.RED, batching.NO_CONCLUSIVE_RUN, batching.UNKNOWN) == (
        RUNNING,
        RED,
        NO_CONCLUSIVE_RUN,
        UNKNOWN,
    )


def test_bl_1_off_lands_whatever_main_is_doing():
    assert BatchPolicy().enabled is False
    made = decide(_main(RUNNING, 3), _waiting(1, 2), policy=BatchPolicy(), now=NOW)
    assert made.land and made.batch == (1, 2) and made.reason_code == ""


def test_bl_2_a_young_main_run_holds_and_says_when_the_wait_ends():
    made = decide(_main(RUNNING, 12), _waiting(1, 2), policy=ON, now=NOW)
    assert not made.land and made.batch == ()
    assert made.reason_code == BATCH_WAIT
    assert made.reason.startswith("batch wait")
    assert MAIN[:7] in made.reason
    # 45 minutes is the default limit; the run is 12 minutes old.
    assert "21:33 UTC" in made.reason
    assert made.until == NOW + timedelta(minutes=33)


def test_bl_3_enough_waiting_pull_requests_land_without_waiting():
    made = decide(_main(RUNNING, 12), _waiting(1, 2, 3, 4, 5), policy=ON, now=NOW)
    assert made.land and made.batch == (1, 2, 3, 4, 5)
    assert decide(_main(RUNNING, 12), _waiting(1, 2, 3, 4), policy=ON, now=NOW).land is False


def test_bl_4_a_pull_request_that_waited_long_enough_lands_the_batch():
    waiting = [*_waiting(1), Waiting(2, NOW - timedelta(minutes=120))]
    made = decide(_main(RUNNING, 12), waiting, policy=ON, now=NOW)
    assert made.land and made.batch == (1, 2)
    young = [*_waiting(1), Waiting(2, NOW - timedelta(minutes=119))]
    assert decide(_main(RUNNING, 12), young, policy=ON, now=NOW).land is False


def test_bl_4_a_pull_request_with_no_ready_time_is_not_counted_as_old():
    assert decide(_main(RUNNING, 12), [Waiting(1, None)], policy=ON, now=NOW).land is False


def test_bl_5_a_main_run_past_the_limit_no_longer_holds():
    assert decide(_main(RUNNING, 44), _waiting(1), policy=ON, now=NOW).land is False
    assert decide(_main(RUNNING, 45), _waiting(1), policy=ON, now=NOW).land is True


@pytest.mark.parametrize("state", [GREEN, NO_CONCLUSIVE_RUN])
def test_bl_6_an_idle_main_lands_every_ready_pull_request_in_order(state):
    made = decide(_main(state), _waiting(4, 2, 9), policy=ON, now=NOW)
    assert made.land and made.batch == (4, 2, 9)


def test_bl_7_a_red_main_is_not_this_rules_to_hold():
    made = decide(_main(RED), _waiting(1), policy=ON, now=NOW)
    assert made.land and made.reason_code == ""


@pytest.mark.parametrize("main", [None, MainState("main", "", UNKNOWN, reason="the forge could not be read")])
def test_bl_8_an_unreadable_main_lands_as_before(main):
    made = decide(main, _waiting(1, 2), policy=ON, now=NOW)
    assert made.land and made.batch == (1, 2)


def test_bl_9_a_head_just_landed_with_no_run_yet_holds_for_the_settle_time():
    no_run = _main(NO_CONCLUSIVE_RUN, run_id=0)
    just = decide(no_run, _waiting(1), policy=ON, now=NOW, last_landed_at=NOW - timedelta(minutes=1))
    assert not just.land and just.reason_code == BATCH_WAIT and just.reason.startswith("batch wait")
    later = decide(no_run, _waiting(1), policy=ON, now=NOW, last_landed_at=NOW - timedelta(minutes=5))
    assert later.land
    assert decide(no_run, _waiting(1), policy=ON, now=NOW, last_landed_at=None).land
    # A head whose run was cancelled has a run: that is not "about to start".
    cancelled = _main(NO_CONCLUSIVE_RUN, run_id=7)
    assert decide(cancelled, _waiting(1), policy=ON, now=NOW, last_landed_at=NOW - timedelta(minutes=1)).land


def test_bl_10_nothing_ready_holds_nothing():
    made = decide(_main(RUNNING, 3), [], policy=ON, now=NOW)
    assert made.land and made.batch == ()


# -- the config ---------------------------------------------------------------------


def test_bl_11_off_by_default_and_read_from_its_table():
    assert LanderConfig().batch_landing == BatchPolicy()
    assert parse_config(RAW).batch_landing.enabled is False
    read = parse_config(
        RAW + "[batch_landing]\nenabled = true\nmain_run_minutes = 30\nmax_waiting = 3\nmax_wait_minutes = 60\n"
    ).batch_landing
    assert read == BatchPolicy(enabled=True, main_run_minutes=30, max_waiting=3, max_wait_minutes=60)
    defaults = parse_config(RAW + "[batch_landing]\nenabled = true\n").batch_landing
    assert (defaults.main_run_minutes, defaults.max_waiting, defaults.max_wait_minutes, defaults.settle_minutes) == (
        45,
        5,
        120,
        5,
    )


@pytest.mark.parametrize(
    "bad",
    ['enabled = "yes"', "enabled = 1", "max_waiting = 0", "max_waiting = true", "main_run_minutes = -1", 'max_wait_minutes = "x"'],
)
def test_bl_11_bad_values_are_refused(bad):
    with pytest.raises(LanderRefused, match="batch_landing"):
        parse_config(RAW + "[batch_landing]\n" + bad + "\n")


def test_bl_11_this_repository_turns_it_on():
    own = parse_config((ROOT / ".axiom" / "release-lander.toml").read_text(encoding="utf-8"))
    assert own.batch_landing.enabled is True


# -- the actor ----------------------------------------------------------------------


class _Effects:
    def __init__(self) -> None:
        self.landed: list[int] = []

    def head(self, number):
        return HEAD

    def apply(self, number, fix, head_sha):  # pragma: no cover
        raise AssertionError("nothing is applied")

    def rerun(self, number, sha):
        return "passing"

    def land(self, number, sha, method):
        self.landed.append(number)

    def close(self, number, sha):  # pragma: no cover
        raise AssertionError("nothing is closed")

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


def _green(number: int, **over) -> OpenPull:
    fields = {
        "number": number, "title": "t", "head_sha": HEAD, "head_ref": f"b{number}", "files": (f"src/a{number}.py",),
        "checks": "passing", "mergeable": True, "created_at": NOW - timedelta(minutes=10),
    }
    return OpenPull(**{**fields, **over})


def _act(tmp_path, pulls, window):
    effects = _Effects()
    result = run_actor(
        pulls, repo=REPO, config=parse_config(RAW), state_dir=tmp_path, effects=effects,
        gate=ApprovalGate(InMemoryActionStore()), provider=_Fixes(), environ={}, batch_window=window,
    )
    return effects, {o.number: o for o in result.outcomes}


def _window(main, seen: list | None = None):
    def window(waiting):
        if seen is not None:
            seen.append([w.number for w in waiting])
        return decide(main, waiting, policy=ON, now=NOW)

    return window


def test_bl_12_a_hold_lands_nothing_and_each_ready_pull_request_says_why(tmp_path):
    seen: list = []
    pulls = [_green(1), _green(2), _green(3, labels=("hold: owner review",)), _green(4, draft=True)]
    effects, by = _act(tmp_path, pulls, _window(_main(RUNNING, 12), seen))
    assert effects.landed == []
    for number in (1, 2):
        assert by[number].reason.startswith("batch wait") and "batch-wait" in by[number].steps
        assert decision_for(by[number].status, by[number].reason, by[number].steps) == ("hold", BATCH_WAIT)
    # Held by today's rules: its own reason, and never part of the count.
    assert by[3].status == "held" and not by[3].reason.startswith("batch wait")
    assert not by[4].reason.startswith("batch wait")
    assert seen == [[1, 2]]


def test_bl_12_the_wait_never_lands_what_todays_rules_hold(tmp_path):
    """Five waiting pull requests end the wait; the held one among them still does not land."""
    pulls = [_green(n) for n in (1, 2, 3, 4, 5)] + [_green(6, labels=("hold: owner review",)), _green(7, draft=True)]
    effects, by = _act(tmp_path, pulls, _window(_main(RUNNING, 12)))
    assert effects.landed == [1, 2, 3, 4, 5]
    assert by[6].status == "held"


def test_bl_13_a_land_decision_lands_every_ready_pull_request_in_one_pass(tmp_path):
    effects, by = _act(tmp_path, [_green(1), _green(2), _green(3)], _window(_main(GREEN)))
    assert effects.landed == [1, 2, 3]
    assert all(by[n].status == "landed" for n in (1, 2, 3))


def test_bl_13_no_window_is_todays_behaviour(tmp_path):
    effects, _ = _act(tmp_path, [_green(1), _green(2)], None)
    assert effects.landed == [1, 2]


def test_bl_13_a_window_that_fails_lands_as_before(tmp_path):
    def broken(waiting):
        raise RuntimeError("no state")

    effects, _ = _act(tmp_path, [_green(1)], broken)
    assert effects.landed == [1]


def test_bl_14_the_ledger_records_the_hold_once_as_batch_wait(tmp_path):
    for _ in range(2):
        _act(tmp_path, [_green(1)], _window(_main(RUNNING, 12)))
    # The pass's own record (pull request 0) is left out: these are the decisions about #1.
    records = [r for r in JsonlDecisionLedger(tmp_path).records(REPO) if r.pr]
    assert [(r.pr, r.decision, r.reason_code) for r in records] == [(1, "hold", BATCH_WAIT)]
    _act(tmp_path, [_green(1)], _window(_main(GREEN)))
    assert [r.decision for r in JsonlDecisionLedger(tmp_path).records(REPO) if r.pr] == ["hold", "land"]


# -- the skill ----------------------------------------------------------------------


class _Client:
    """Main's runs, as the forge would list them."""

    def __init__(self, rows=None, *, fail: bool = False) -> None:
        self.rows = rows or []
        self.fail = fail
        self.reads = 0

    def workflow_runs(self, repo, workflow, branch, *, per_page=30):
        self.reads += 1
        if self.fail:
            raise CIClientError("no network")
        return self.rows

    def branch_head(self, repo, branch):
        if self.fail:
            raise CIClientError("no network")
        return MAIN

    def jobs(self, repo, run_id):
        return []

    def is_ancestor(self, repo, older, newer):
        return True


def _run_row(status: str, conclusion: str | None, started: datetime) -> dict:
    stamp = started.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "id": 9, "name": "CI", "path": ".github/workflows/ci.yml", "event": "push", "status": status,
        "conclusion": conclusion, "head_branch": "main", "head_sha": MAIN, "run_attempt": 1,
        "created_at": stamp, "run_started_at": stamp, "updated_at": stamp, "head_commit": {"message": "change"},
    }


def _skill_act(tmp_path, monkeypatch, toml: str, client: _Client):
    from axiom.extensions.builtins.release.lander import actor

    for key in ("AXIOM_LANDER_KILL", "GITHUB_EVENT_NAME", "AXIOM_RELEASE_LOCK", "AXIOM_CI_BUDGET_STATE"):
        monkeypatch.delenv(key, raising=False)
    effects = _Effects()
    monkeypatch.setattr(actor, "GitEffects", lambda **_kw: effects)
    monkeypatch.setattr(actor, "resolve_fix_provider", lambda _name: _Fixes())
    path = tmp_path / "lander.toml"
    path.write_text(toml, encoding="utf-8")
    pull = {"number": 7, "title": "t", "head_sha": HEAD, "head_ref": "b", "files": ["src/a.py"], "checks": "passing", "mergeable": True}
    result = lander_skill.land(
        {"repo": REPO, "config": str(path), "act": True, "no_ci_lint": True, "pulls": [pull], "_client": client,
         "_lock_forge": NullLockForge()},
        SkillContext(registry=SkillRegistry(), state_dir=tmp_path, logger=logging.getLogger("t")),
    )
    assert result.ok
    return effects, result.value


BATCHING = RAW + "[batch_landing]\nenabled = true\n"


def test_bl_15_the_skill_holds_while_mains_run_is_young(tmp_path, monkeypatch, capsys):
    started = datetime.now(UTC) - timedelta(minutes=5)
    effects, value = _skill_act(tmp_path, monkeypatch, BATCHING, _Client([_run_row("in_progress", None, started)]))
    assert effects.landed == []
    assert value["outcomes"][0]["reason"].startswith("batch wait")
    assert value["batch_landing"]["main"]["state"] == RUNNING


def test_bl_15_the_skill_lands_when_main_is_idle(tmp_path, monkeypatch, capsys):
    started = datetime.now(UTC) - timedelta(minutes=30)
    effects, _ = _skill_act(tmp_path, monkeypatch, BATCHING, _Client([_run_row("completed", "success", started)]))
    assert effects.landed == [7]


def test_bl_15_off_reads_nothing_more_and_lands(tmp_path, monkeypatch, capsys):
    started = datetime.now(UTC) - timedelta(minutes=5)
    off = _Client([_run_row("in_progress", None, started)])
    effects, value = _skill_act(tmp_path, monkeypatch, RAW, off)
    assert effects.landed == [7]
    assert value.get("batch_landing") is None
    on = _Client([_run_row("in_progress", None, started)])
    _skill_act(tmp_path, monkeypatch, BATCHING, on)
    assert on.reads == off.reads + 1


def test_bl_15_a_forge_that_cannot_be_read_lands_as_before(tmp_path, monkeypatch, capsys):
    effects, _ = _skill_act(tmp_path, monkeypatch, BATCHING, _Client(fail=True))
    assert effects.landed == [7]


def test_bl_16_the_report_names_who_waits_and_until_when(tmp_path, monkeypatch, capsys):
    for key in ("AXIOM_LANDER_KILL", "GITHUB_EVENT_NAME", "AXIOM_RELEASE_LOCK"):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "lander.toml"
    path.write_text(BATCHING, encoding="utf-8")
    started = datetime.now(UTC) - timedelta(minutes=5)
    pull = {"number": 7, "title": "t", "head_sha": HEAD, "head_ref": "b", "files": ["src/a.py"], "checks": "passing",
            "mergeable": True, "approval": "approved"}
    result = lander_skill.land(
        {"repo": REPO, "config": str(path), "format": "text", "no_ci_lint": True, "pulls": [pull],
         "_client": _Client([_run_row("in_progress", None, started)]), "_lock_forge": NullLockForge()},
        SkillContext(registry=SkillRegistry(), state_dir=tmp_path, logger=logging.getLogger("t")),
    )
    assert result.ok
    ready = [item["number"] for item in result.value["ready"]]
    row = result.value.get("batch_wait")
    assert ready == [7]
    assert row["numbers"] == ready and row["reason_code"] == BATCH_WAIT and "still running" in row["sentence"]
    assert "Batch landing: #7 ready and waiting." in capsys.readouterr().out
    assert "waiting for main's run" in verdict.verdict_for(result.value, 7).headline


# -- the note -----------------------------------------------------------------------


def _report(batch_wait=None) -> dict:
    report = {"ready": [{"number": 7, "title": "t", "reasons": []}]}
    if batch_wait is not None:
        report["batch_wait"] = batch_wait
    return report


def test_bl_16_the_note_on_a_ready_pull_request_says_it_waits_for_mains_run():
    plain = verdict.verdict_for(_report(), 7)
    made = decide(_main(RUNNING, 12), _waiting(7), policy=ON, now=NOW)
    waiting = verdict.verdict_for(_report(batching.report_row(made, [7])), 7)
    assert plain.headline == "Ready: RIVET lands this on its next run."
    assert "waiting for main's run" in waiting.headline
    assert any("21:33 UTC" in line for line in waiting.why)
    assert waiting.state == "lands" and waiting.who == "nobody"
    assert waiting.key != plain.key
    # A land decision adds no row, and a pull request the row does not name is unchanged.
    assert batching.report_row(decide(_main(GREEN), _waiting(7), policy=ON, now=NOW), [7]) is None
    assert verdict.verdict_for(_report(batching.report_row(made, [8])), 7).headline == plain.headline


def test_bl_16_the_note_key_does_not_change_from_pass_to_pass():
    first = decide(_main(RUNNING, 12), _waiting(7), policy=ON, now=NOW)
    second = decide(_main(RUNNING, 20), _waiting(7), policy=ON, now=NOW + timedelta(minutes=8))
    one = verdict.verdict_for(_report(batching.report_row(first, [7])), 7)
    two = verdict.verdict_for(_report(batching.report_row(second, [7])), 7)
    assert one.key == two.key
