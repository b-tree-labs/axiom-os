"""A recorded owner approval clears the protected-path hold; a fixer outage never holds.

Acceptance:
  AP-1 The label ``approved-by-owner`` counts only when the latest time it was added was by
       an approver (the owner or a ``[raci] approvers`` login), read from the events API. Added
       by anyone else, it is refused and the reason names who added it.
  AP-2 A comment from an approver that starts ``Approved:`` (or ``/rivet approve``) with a
       reason counts. One without a reason, or from anyone else, does not.
  AP-3 A commit after the approval, other than merging the base in, makes it stale: approve
       again.
  AP-4 With no valid approval the protected hold stays, and its reason says exactly how to
       approve (and why a given approval did not count).
  AP-5 An approved protected pull request is handed to the lander without its protected
       paths, so it lands like any other: CI green, main green, in a batch.
  AP-6 ``/rivet approve <reason>`` is a command: it acknowledges; without a reason it asks for one.
  FX-1 "fixer unavailable" is not a hold: it reads "red: <check>; auto-fix unavailable
       (<cause>)", is a wait for the author and not the owner's decision.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import rivet_approval  # noqa: E402
import rivet_remind  # noqa: E402
from rivet_approval import approval, approval_hint, fixer_outcome  # noqa: E402

OWNERS = ("benjaminbooth",)
LABEL = "approved-by-owner"
T0 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def at(hour: int) -> str:
    return datetime(2026, 12, 14, hour, 0, tzinfo=UTC).isoformat().replace("+00:00", "Z")


def labeled(login: str, hour: int, name: str = LABEL) -> dict:
    return {"event": "labeled", "label": {"name": name}, "actor": {"login": login}, "created_at": at(hour)}


def comment(login: str, body: str, hour: int) -> dict:
    return {"author": {"login": login}, "body": body, "createdAt": at(hour)}


def commit(hour: int, headline: str = "fix: a change") -> dict:
    return {"oid": f"c{hour}", "committedDate": at(hour), "messageHeadline": headline}


def check(**kw):
    base = dict(labels=(), events=[], comments=[], commits=[commit(9)], approvers=OWNERS, label=LABEL)
    base.update(kw)
    return approval(**base)


def test_ap1_the_owners_label_counts():
    found = check(labels=(LABEL,), events=[labeled("benjaminbooth", 11)])
    assert found.ok and found.by == "benjaminbooth" and found.how == "label"


def test_ap1_a_label_from_anyone_else_is_refused_and_named():
    found = check(labels=(LABEL,), events=[labeled("benjaminbooth", 10), labeled("mallory", 11)])
    assert not found.ok
    assert "mallory" in found.why_not and LABEL in found.why_not


def test_ap1_a_removed_label_does_not_count():
    assert not check(labels=(), events=[labeled("benjaminbooth", 11)]).ok


def test_ap1_an_unreadable_event_list_does_not_count():
    found = check(labels=(LABEL,), events=None)
    assert not found.ok and "could not read" in found.why_not


def test_ap2_an_owner_comment_with_a_reason_counts():
    for body in ("Approved: Ben approved in chat 2026-12-14", "  approved: ok to ship", "/rivet approve chat yes"):
        found = check(comments=[comment("benjaminbooth", body, 11)])
        assert found.ok, body
        assert found.how == "comment"


def test_ap2_no_reason_or_someone_else_does_not_count():
    assert not check(comments=[comment("benjaminbooth", "Approved:", 11)]).ok
    assert not check(comments=[comment("benjaminbooth", "Approved: ", 11)]).ok
    found = check(comments=[comment("mallory", "Approved: trust me", 11)])
    assert not found.ok and "mallory" in found.why_not


def test_ap2_an_edited_comment_does_not_count_and_says_so():
    """Anyone who may edit comments could turn an owner's old remark into an approval."""
    edited = {**comment("benjaminbooth", "Approved: fine", 10), "includesCreatedEdit": True}
    seen = check(comments=[edited])
    assert not seen.ok and "was edited" in seen.why_not
    assert check(comments=[edited, comment("benjaminbooth", "Approved: fine", 11)]).ok


def test_ap3_a_commit_after_the_approval_makes_it_stale():
    found = check(comments=[comment("benjaminbooth", "Approved: yes", 11)], commits=[commit(9), commit(12)])
    assert not found.ok and "approve again" in found.why_not


def test_ap3_merging_the_base_in_after_the_approval_keeps_it():
    merges = [commit(9), commit(12, "Merge branch 'main' into feat/x"),
              commit(13, "Merge remote-tracking branch 'origin/main' into feat/x")]
    assert check(comments=[comment("benjaminbooth", "Approved: yes", 11)], commits=merges).ok


def test_ap3_the_latest_valid_approval_wins():
    found = check(
        comments=[comment("benjaminbooth", "Approved: first", 11), comment("benjaminbooth", "Approved: again", 13)],
        commits=[commit(9), commit(12)],
    )
    assert found.ok


def test_ap4_the_hint_says_exactly_how_to_approve():
    hint = approval_hint(LABEL, OWNERS)
    assert LABEL in hint and "Approved: <reason>" in hint and "benjaminbooth" in hint
    assert "lands it after CI" in hint


def test_ap4_the_protected_option_offers_the_approval():
    rivet_remind.configure(owner="benjaminbooth")
    options = rivet_remind.options_for("protected:security", rerunning=())
    assert options[0].action == "approve"
    assert "Approved:" in options[0].tradeoff
    assert any(o.action == "merge" for o in options)
    assert rivet_remind._recommend(options, "protected:security", ()).action == "hold"
    assert rivet_remind._recommend(options, "protected:deploy", ()).action == "approve"


def test_ap5_run_land_hands_an_approved_pull_request_over_without_its_paths():
    # What _clear_approved does with the pull request is tested in test_rivet_relay.py.
    source = (ACTION / "scripts" / "rivet_remind.py").read_text(encoding="utf-8")
    act = source.index("acted = _act(")
    assert source.index("_clear_approved(") < act


def test_ap6_approve_is_a_command_that_needs_a_reason():
    rivet_remind.configure(owner="benjaminbooth")
    assert rivet_remind.parse_command("/rivet approve shipped in chat") == ("approve", "shipped in chat")
    plan = rivet_remind.command_plan(("approve", "shipped in chat"), author="benjaminbooth", number=5,
                                     repo="o/r", state={})
    assert plan and plan[0][:2] == ["pr", "comment"] and "lands it after CI" in plan[0][-1]
    ask = rivet_remind.command_plan(("approve", ""), author="benjaminbooth", number=5, repo="o/r", state={})
    assert "Approved: <reason>" in ask[0][-1]
    assert rivet_remind.command_plan(("approve", "x"), author="mallory", number=5, repo="o/r", state={}) == []


def test_fx1_a_fixer_outage_reads_as_red_with_the_cause_and_is_not_a_decision():
    reason = ('fixer unavailable: model call failed: provider rejected request [rivet-fixer] HTTP 403: '
              '{"error":{"message":"Key limit exceeded (monthly limit)."}}')
    status, text = fixer_outcome("escalated", reason, ("Frontend tests", "vitest"))
    assert status == "waiting"
    assert text == "red: Frontend tests, vitest; auto-fix unavailable (key limit)"
    assert not rivet_remind.needs_owner(status, text)
    assert not rivet_remind.is_a_decision(status, text)


def test_fx1_other_causes_and_no_names():
    status, text = fixer_outcome("escalated", "fixer unavailable: model call failed: timeout", ())
    assert (status, text) == ("waiting", "red: its checks; auto-fix unavailable (model call failed)")
    assert fixer_outcome("escalated", "protected:data", ("x",)) == ("escalated", "protected:data")


def test_fx1_the_outcome_loop_rewrites_it():
    source = (ACTION / "scripts" / "rivet_remind.py").read_text(encoding="utf-8")
    loop = source[source.index("    for outcome in acted.outcomes:"):]
    assert loop.index("rivet_approval.fixer_outcome(") < loop.index("decision = decide_pull(")


def test_module_has_no_merge_call():
    text = (ACTION / "scripts" / "rivet_approval.py").read_text(encoding="utf-8")
    assert '"merge"' not in text
    assert rivet_approval.DEFAULT_LABEL == LABEL
