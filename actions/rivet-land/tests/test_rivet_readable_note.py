"""One short note on a pull request that a person can read at a glance and that stays true.

  RR-1  No note holds an image: one kept in a private repository is a large broken box.
  RR-2  The first line says what is true. A line that would say "nothing" is left out.
  RR-3  The note repeats neither the pull request's description, nor the lander's JSON or
        version, nor rules that do not apply to it.
  RR-4  Each state names who acts and what they do, and links each failing check.
  RR-5  A pull request's state is its RIVET check. Every pass removes the comments that ask for
        nothing, finished pull requests included, with one read. A question stays.
  RR-6  Only a bot's comment is removed.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import rivet_charts  # noqa: E402
import rivet_note  # noqa: E402
import rivet_warn_comment as card  # noqa: E402

NOW = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)
RED = [rivet_note.Check("Lint", "https://x/1"), rivet_note.Check("Unit", "https://x/2")]


def facts(**kw):
    return rivet_note.Facts(**{"repo": "octo/widgets", "number": 7, "now": NOW, "passed": 3, **kw})


def note(status="waiting", reason="", hold=None, labels=(), **kw):
    outcome = {"number": 7, "status": status, "reason": reason} if status else None
    return card.note_text(outcome=outcome, facts=facts(**kw), hold=hold, labels=list(labels))


HOLD = {"reason": "waiting on the DNS cutover.", "releases": "octo-owner", "review_by_text": "Oct 30"}
CASES = [
    (note(), "🟢 **Ready: RIVET merges this on its next pass.**", ""),
    (note(reason="checks not green", running=2), "🔵 **Its checks are still running.**", ""),
    (note(None, passed=0), "🔵 **Waiting for its checks.**", ""),
    (note("escalated", "checks not green", failing=RED), "🔴 **2 checks are failing.**", "the author"),
    (note("escalated", "conflict"), "🔴 **It conflicts with main.**", "the author"),
    (note(reason="draft"), "⚪ **This is a draft.**", "the author"),
    (note("escalated", "protected:security"), "🟡 **An owner has to approve this.**", "an owner"),
    (note("escalated", "human_route"), "🟡 **An owner has to approve this.**", "an owner"),
    (note(reason="waiting on ada"), "🟡 **Waiting for ada's review.**", "ada"),
    (note("escalated", "try-cap"), "🟡 **This needs a person.**", ""),
    (note(reason="foreign-claim:do-not-merge", hold=HOLD), "🟡 **Held: waiting on the DNS cutover.**", ""),
    (note("landed"), "🟣 **Merged by RIVET.**", ""),
    (note(None, state="merged", merge_sha="abc1234def", merged_by="app/rivet", merged_at=NOW), "🟣 **Merged on 2026-12-29 21:00 UTC by rivet as", ""),
]


@pytest.mark.parametrize(("body", "first", "who"), CASES)
def test_rr2_rr4_the_first_line_says_what_is_true_and_who_acts(body, first, who):
    assert body.splitlines()[0].startswith(first)
    assert ("**Next, " in body) == bool(who)
    if who:
        assert f"**Next, {who}:**" in body
    assert "Nothing" not in body and "foreign-claim" not in body and "human_route" not in body
    assert len(body.strip().splitlines()) <= 9


@pytest.mark.parametrize("body", [case[0] for case in CASES])
def test_rr1_rr3_no_image_no_json_and_no_boilerplate(body):
    for noise in ("<img", "![", ".svg", "{", "axiom-os-lm", "batching gate", "For reviewers", "Lander record"):
        assert noise not in body


def test_rr1_nothing_in_the_action_can_draw_or_store_a_picture():
    for script in (Path(card.__file__).parent).glob("*.py"):
        assert "<img" not in script.read_text(encoding="utf-8"), script.name
    assert not hasattr(rivet_charts, "chart_block")


def test_rr4_each_failing_check_is_a_link_and_the_counts_are_in_the_footer():
    body = note("escalated", "checks not green", failing=RED, running=1)
    assert "**Failing:** [Lint](https://x/1), [Unit](https://x/2)" in body
    assert "3 passed, 2 failing, 1 running" in body.splitlines()[-1]


def test_a_hold_is_the_reason_even_when_a_check_fails_and_still_shows_the_check():
    body = note("skipped", "foreign-claim:do-not-merge", hold=HOLD, failing=RED[:1])
    assert "Held:" in body and "[Lint]" in body and "Review by Oct 30." in body
    assert "octo-owner, then remove the do-not-merge label." in body


def test_a_hold_whose_reason_starts_with_held_does_not_say_it_twice():
    assert "**Held: until the budget reset.**" in note(hold={"reason": "Held until the budget reset."}, labels=["do-not-merge"])


def node(number, body, *, state="OPEN", author="Bot", **kw):
    check = {"__typename": "CheckRun", "name": "Lint", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": "https://x/1",
             "completedAt": "2026-12-29T20:00:00Z", "checkSuite": {"workflowRun": {"workflow": {"name": "CI"}}}}
    return {"number": number, "state": state, "labels": {"nodes": []},
            "comments": {"nodes": [{"databaseId": number * 10, "body": body, "createdAt": "2026-12-29T20:00:00Z", "author": {"__typename": author}}]},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": [check]}}}}]}, **kw}


@pytest.fixture
def forge(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    state = SimpleNamespace(open=[], done=[], calls=calls, gone=[])

    def gh(args):
        calls.append(args)
        if args[:2] == ["api", "graphql"]:
            data = {"data": {"repository": {"open": {"nodes": state.open}, "done": {"nodes": state.done}}}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(data), stderr="")
        assert args[:3] == ["api", "-X", "DELETE"]
        state.gone.append(int(args[3].rsplit("/", 1)[1]) // 10)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(card, "_gh", gh)
    return state


OLD = f"{card.MARKER}\n<img src='x'> Not landing yet: 1 checks still running."


CLEARED = "<!-- rivet-needs-octo -->\n<!-- rivet-needs-octo-state {} -->\n\n## Rivet: the earlier hold cleared\n"
ASKS = "<!-- rivet-needs-octo -->\n\n## An owner has to approve this"


def test_rr5_comments_that_ask_for_nothing_go_and_a_question_stays(forge):
    forge.open = [node(1, OLD), node(2, CLEARED), node(3, ASKS)]
    forge.done = [node(4, OLD, state="MERGED")]
    assert card.tidy("octo/widgets") == 3
    assert sorted(forge.gone) == [1, 2, 4]
    assert sum(a[:2] == ["api", "graphql"] for a in forge.calls) == 1


def test_rr6_only_a_bots_comment_that_starts_with_the_marker_goes(forge):
    forge.open = [node(1, OLD, author="User"), node(2, f"> {OLD}"), node(3, CLEARED, author="User"), node(4, "no note")]
    assert card.tidy("octo/widgets") == 0 and not forge.gone


def test_rr5_comments_that_cannot_be_read_change_nothing(monkeypatch):
    monkeypatch.setattr(card, "_gh", lambda args: SimpleNamespace(returncode=1, stdout="", stderr="no"))
    assert card.tidy("octo/widgets") == 0


def test_rr5_every_pass_tidies_and_none_writes_a_status_note():
    text = (Path(card.__file__).parents[1] / "action.yml").read_text(encoding="utf-8")
    step = text.split("- name: Remove comments that ask for nothing")[1].split("- name:")[0]
    assert "--refresh" in step and "github.event_name" not in step
    source = Path(card.__file__).read_text(encoding="utf-8")
    assert '"comment"' not in source and "POST" not in source and "PATCH" not in source


def test_check_counts():
    rollup = [{"conclusion": "SUCCESS"}, {"conclusion": "FAILURE"}, {"conclusion": "SKIPPED"},
              {"status": "IN_PROGRESS", "conclusion": ""}, {"state": "SUCCESS"}]
    assert rivet_charts.check_counts(rollup) == (2, 1, 1)
