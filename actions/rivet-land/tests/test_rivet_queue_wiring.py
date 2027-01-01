"""The landing queue is wired into every merge the action's lander makes.

Acceptance:
  QW-1 The effects the lander gets read the queue just before a merge: a pull request the
       queue will not take reads as not passing, with the queue's reason; a merge is counted
       and proved on the default branch.
  QW-2 The lander is given the open set oldest first, without what the queue kept out.
  QW-3 A queue that cannot be prepared lands nothing in that pass.
  QW-5 The next member of a batch that passed waits for a check that just restarted, and a
       merge GitHub refused for that is tried again.
  QW-6 Where a rule lets only RIVET update main, a merge ``gh`` gives up on by itself is asked
       of GitHub's server, pinned to the same head and never forced. The server's no stands.
  QW-4 Red main or a merge not on main keeps the needs issue open and leads it.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import pytest  # noqa: E402
import rivet_queue  # noqa: E402
import rivet_remind  # noqa: E402

from axiom.extensions.builtins.release.lander import actor  # noqa: E402

SOURCE = (ACTION / "scripts" / "rivet_remind.py").read_text(encoding="utf-8")


class _Lander:
    token_env = "GH_TOKEN"
    claim_label = "claimed"
    approval_ttl_hours = 72


class _Guard:
    def __init__(self, why: str) -> None:
        self.why = why
        self.landed_calls: list[tuple[int, str]] = []

    def may_land(self, number: int, sha: str) -> str:
        return self.why

    def landed(self, number: int, sha: str) -> None:
        self.landed_calls.append((number, sha))

    def wait_for(self, number: int, sha: str) -> bool:
        self.waits -= 1
        return self.waits >= 0

    waits = 0


def _effects(monkeypatch, tmp_path, guard):
    captured = {}

    def fake_run_actor(loaded, **kwargs):
        captured["effects"] = kwargs["effects"]
        captured["loaded"] = loaded
        return None

    monkeypatch.setattr(actor, "run_actor", fake_run_actor)
    rivet_remind._act(client=None, repo="o/r", loaded=[object()], lander=_Lander(), state_dir=tmp_path, guard=guard)
    return captured["effects"]


def test_qw1_a_refusal_reads_as_not_passing_with_the_queue_reason(monkeypatch, tmp_path):
    monkeypatch.setattr(actor.GitEffects, "rerun", lambda self, n, sha: "passing")
    effects = _effects(monkeypatch, tmp_path, _Guard("main is red at abc1234"))
    assert effects.rerun(7, "s") == rivet_queue.QUEUE_TAG + "main is red at abc1234"


def test_qw1_no_refusal_and_not_passing_are_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(actor.GitEffects, "rerun", lambda self, n, sha: "passing")
    assert _effects(monkeypatch, tmp_path, _Guard("")).rerun(7, "s") == "passing"
    monkeypatch.setattr(actor.GitEffects, "rerun", lambda self, n, sha: "pending")
    assert _effects(monkeypatch, tmp_path, _Guard("anything")).rerun(7, "s") == "pending"


def test_qw1_a_merge_is_reported_to_the_queue_after_it_succeeds(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(actor.GitEffects, "land", lambda self, n, sha, m: seen.append((n, sha, m)))
    guard = _Guard("")
    _effects(monkeypatch, tmp_path, guard).land(7, "s", "merge")
    assert seen == [(7, "s", "merge")]
    assert guard.landed_calls == [(7, "s")]


def test_qw1_a_refused_merge_is_not_counted(monkeypatch, tmp_path):
    def refuse(self, n, sha, m):
        raise actor.LanderRefused("Required status check is queued")

    monkeypatch.setattr(actor.GitEffects, "land", refuse)
    guard = _Guard("")
    try:
        _effects(monkeypatch, tmp_path, guard).land(7, "s", "merge")
    except actor.LanderRefused:
        pass
    assert guard.landed_calls == []


def test_qw5_a_tested_member_waits_for_a_check_its_claim_label_restarted(monkeypatch, tmp_path):
    states = iter(["pending", "passing"])
    monkeypatch.setattr(actor.GitEffects, "rerun", lambda self, n, sha: next(states))
    guard = _Guard("")
    guard.waits = 3
    assert _effects(monkeypatch, tmp_path, guard).rerun(7, "s") == "passing"
    assert guard.waits == 2


def test_qw5_the_queue_seeing_the_restarted_check_waits_too(monkeypatch, tmp_path):
    monkeypatch.setattr(actor.GitEffects, "rerun", lambda self, n, sha: "passing")
    guard = _Guard("")
    whys = iter(["waiting for PR batching check to finish", ""])
    guard.may_land = lambda n, sha: next(whys)
    guard.waits = 3
    assert _effects(monkeypatch, tmp_path, guard).rerun(7, "s") == "passing"


def test_qw5_a_refused_merge_is_tried_again_and_counted_once(monkeypatch, tmp_path):
    tries = []

    def refuse_twice(self, n, sha, m):
        tries.append((n, sha))
        if len(tries) < 3:
            raise actor.LanderRefused("not mergeable: the base branch policy prohibits the merge.")

    monkeypatch.setattr(actor.GitEffects, "land", refuse_twice)
    guard = _Guard("")
    guard.waits = 5
    _effects(monkeypatch, tmp_path, guard).land(7, "s", "merge")
    assert tries == [(7, "s")] * 3
    assert guard.landed_calls == [(7, "s")]


def test_qw5_any_other_refusal_or_no_time_left_is_raised_at_once(monkeypatch, tmp_path):
    for text, waits in (("force-push is not allowed", 5), ("base branch policy prohibits the merge", 0)):
        tries = []

        def refuse(self, n, sha, m, text=text, tries=tries):
            tries.append(n)
            raise actor.LanderRefused(text)

        monkeypatch.setattr(actor.GitEffects, "land", refuse)
        guard = _Guard("")
        guard.waits = waits
        with pytest.raises(actor.LanderRefused):
            _effects(monkeypatch, tmp_path, guard).land(7, "s", "merge")
        assert tries == [7] and guard.landed_calls == []


def _land_block() -> str:
    """From preparing the queue to handing the lander its pull requests."""
    start = SOURCE.index("queue = _queue_for(")
    act = SOURCE.index("acted = _act(")
    return SOURCE[start: act + 400]


def test_qw2_the_lander_gets_the_open_set_oldest_first_without_the_excluded():
    block = _land_block()
    assert "_for_lander(" in block  # what it leaves out: test_rivet_findings_fixer.py, RX-1 and RX-2
    assert "key=lambda pull: pull.number" in block
    assert "guard=queue" in block


def test_qw3_an_unprepared_queue_lands_nothing():
    block = SOURCE[SOURCE.index("queue = _queue_for(") - 200:]
    block = block[: block.index("acted = _act(") + 400]
    assert "may_act = False" in block
    assert "lander if may_act else dataclasses.replace(lander, auto_allowed=())" in block


def test_qw4_the_notice_leads_the_needs_issue():
    rivet_remind.configure(owner="octo")
    body = rivet_remind.issue_body([], now=datetime(2026, 12, 14, tzinfo=UTC), notice="**Landing is paused:** main is red.")
    assert body.index("Landing is paused") < body.index("Pull requests waiting")


def test_qw4_a_notice_keeps_the_issue_open_with_no_rows(tmp_path):
    calls: list[list[str]] = []

    def client(args):
        calls.append(args)
        if args[:2] == ["issue", "list"]:
            return rivet_remind.Cmd(0, '[{"number": 5, "title": "RIVET: needs octo", "state": "OPEN"}]', "")
        return rivet_remind.Cmd(0, "", "")

    cfg = rivet_remind.load_reminder_config(_toml(tmp_path), "octo")
    rivet_remind.configure(owner="octo", issue_title=cfg.issue_title, marker=cfg.sticky_marker)
    rivet_remind._publish_issue(client, "o/r", [], cfg, datetime(2026, 12, 14, tzinfo=UTC), notice="main is red")
    assert not any(c[:2] == ["issue", "close"] for c in calls)
    assert any(c[:2] == ["issue", "edit"] for c in calls)
    calls.clear()
    rivet_remind._publish_issue(client, "o/r", [], cfg, datetime(2026, 12, 14, tzinfo=UTC))
    assert any(c[:2] == ["issue", "close"] for c in calls)


def _toml(tmp_path: Path) -> Path:
    path = tmp_path / "release-lander.toml"
    path.write_text('[reminders]\nissue_title = "RIVET: needs octo"\n', encoding="utf-8")
    return path


# -- a rule that lets only RIVET update main ---------------------------------------------------

POLICY = "X Pull request octo/widgets#7 is not mergeable: the base branch policy prohibits the merge."


def _runs(monkeypatch, answers):
    """GitEffects._run, answering by the start of the command. Returns what was run."""
    ran = []

    def run(self, args, **kwargs):
        ran.append(args)
        for start, answer in answers.items():
            if " ".join(args).startswith(start):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return ""

    monkeypatch.setattr(actor.GitEffects, "_run", run)
    return ran


def test_qw6_a_merge_gh_refuses_by_itself_is_asked_of_the_server(monkeypatch, tmp_path):
    ran = _runs(monkeypatch, {"gh pr merge": actor.LanderRefused(POLICY), "gh api -X PUT": '{"merged":true}'})
    guard = _Guard("")
    effects = _effects(monkeypatch, tmp_path, guard)
    effects.delete_head = False
    effects.land(7, "abc", "merge")
    put = next(a for a in ran if "PUT" in a)
    assert put[4].endswith("/pulls/7/merge") and "sha=abc" in put and "merge_method=merge" in put
    assert not any("--admin" in a for a in ran)
    assert guard.landed_calls == [(7, "abc")]


def test_qw6_the_server_has_the_last_word(monkeypatch, tmp_path):
    no = actor.LanderRefused("Required status check \"tests\" is failing. (HTTP 405)")
    ran = _runs(monkeypatch, {"gh pr merge": actor.LanderRefused(POLICY), "gh api -X PUT": no})
    guard = _Guard("")
    guard.waits = 1
    with pytest.raises(actor.LanderRefused, match="policy prohibits"):
        _effects(monkeypatch, tmp_path, guard).land(7, "abc", "merge")
    assert sum("PUT" in a for a in ran) == 2 and guard.landed_calls == []


@pytest.mark.parametrize(("refusals", "lands"), [(2, True), (99, False)])
def test_qw8_a_required_check_that_just_restarted_is_waited_out(monkeypatch, tmp_path, refusals, lands):
    """SoilMetrix #3953, 2026-12-30: the fix for a red main passed everything and was refused,
    because a label had restarted a required check seconds before."""
    ran, waited, left = [], [], [refusals]

    def run(self, args, **kwargs):
        ran.append(args)
        if args[:3] == ["gh", "pr", "merge"]:
            raise actor.LanderRefused(POLICY)
        if "PUT" in args and left[0]:
            left[0] -= 1
            raise actor.LanderRefused('Required status check "batching" is expected. (HTTP 405)')
        return ""

    monkeypatch.setattr(actor.GitEffects, "_run", run)
    guard = _Guard("")
    guard.waits = 0
    effects = _effects(monkeypatch, tmp_path, guard)
    effects.delete_head = False
    monkeypatch.setattr(rivet_remind.time, "sleep", waited.append)
    if lands:
        effects.land(7, "abc", "merge")
        assert waited == [10, 20] and guard.landed_calls == [(7, "abc")]
    else:
        with pytest.raises(actor.LanderRefused, match="policy prohibits"):
            effects.land(7, "abc", "merge")
        assert waited == [10, 20, 30] and guard.landed_calls == []


STACKED = ("gh: Merging stacked PRs via this endpoint is not supported. Use the asynchronous merge "
           "endpoint instead. (HTTP 403)")


@pytest.mark.parametrize(("base", "lands"), [("main", True), ("feat/below", False)])
def test_qw9_the_bottom_of_a_stack_lands_through_the_asynchronous_merge(monkeypatch, tmp_path, base, lands):
    """SoilMetrix #3938, 2026-12-30: a draft based on it made GitHub refuse the merge, and
    everything tested behind it waited for another run."""
    ran = _runs(monkeypatch, {
        "gh pr merge": actor.LanderRefused(POLICY),
        "gh api -X PUT repos/o/r/pulls/7/merge-async": '{"status":"merged","details":{}}',
        "gh api -X PUT": actor.LanderRefused(STACKED),
        "gh pr view": json.dumps({"baseRefName": base, "headRefOid": "abc"}),
        "gh repo view": '{"defaultBranchRef":{"name":"main"}}',
    })
    guard = _Guard("")
    effects = _effects(monkeypatch, tmp_path, guard)
    effects.delete_head = False
    if lands:
        effects.land(7, "abc", "merge")
        assert guard.landed_calls == [(7, "abc")]
        assert "sha=abc" in next(a for a in ran if any("merge-async" in part for part in a))
    else:
        with pytest.raises(actor.LanderRefused):
            effects.land(7, "abc", "merge")
        assert guard.landed_calls == [] and not any("merge-async" in part for a in ran for part in a)
    assert not any("--admin" in a for a in ran)


def test_qw6_no_other_refusal_or_command_goes_to_the_server(monkeypatch, tmp_path):
    ran = _runs(monkeypatch, {"gh": actor.LanderRefused("head branch was modified")})
    with pytest.raises(actor.LanderRefused):
        _effects(monkeypatch, tmp_path, _Guard("")).land(7, "abc", "merge")
    assert not any("PUT" in a for a in ran)
    assert rivet_remind.server_merge(["gh", "pr", "merge", "7", "--auto", "--match-head-commit", "s"], "o/r", POLICY) == []
    assert rivet_remind.server_merge(["gh", "api", "x"], "o/r", POLICY) == []


def test_qw7_only_a_branch_about_to_change_is_claimed(monkeypatch, tmp_path):
    ran = _runs(monkeypatch, {"gh": '{"headRefOid": "s"}'})
    monkeypatch.setattr(actor.GitEffects, "rerun", lambda self, n, sha: "passing")
    guard = _Guard("others land first")
    effects = _effects(monkeypatch, tmp_path, guard)
    effects.delete_head = False
    effects.add_label(7, "claimed")
    effects.rerun(7, "s")
    effects.remove_label(7, "claimed")
    assert ran == []
    guard.why = ""
    effects.add_label(7, "claimed")
    effects.rerun(7, "s")
    effects.land(7, "s", "merge")
    effects.remove_label(7, "claimed")
    assert not any("label" in part for args in ran for part in args), "the label would restart a required check"
    ran.clear()
    effects.add_label(8, "claimed")
    effects.update_branch(8, "s")
    effects.remove_label(8, "claimed")
    ran[:] = [args for args in ran if any("label" in part for part in args)]
    assert len(ran) == 2 and "--add-label" in ran[0] and "--remove-label" in ran[1]
    effects.add_label(9, "other")
    assert "--add-label" in ran[-1]
