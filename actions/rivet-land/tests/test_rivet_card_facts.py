"""#2931: a card names what is true now, in words, and advises only what follows from it."""

from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rivet_charts  # noqa: E402
import rivet_note  # noqa: E402
import rivet_remind  # noqa: E402
import rivet_warn_comment as card  # noqa: E402

NOW = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)


def row(name: str, run: int, conclusion: str = "") -> dict:
    return {
        "name": name, "workflowName": "CI", "conclusion": conclusion,
        "status": "COMPLETED" if conclusion else "IN_PROGRESS",
        "startedAt": "2026-12-29T20:37:22Z", "completedAt": "2026-12-29T20:37:22Z" if conclusion else "",
        "detailsUrl": f"https://github.com/o/r/actions/runs/{run}/job/{run}1",
    }


def pull(checks=(), body="Adds a thing.") -> rivet_remind.PullSnapshot:
    import dataclasses

    values = {"number": 7, "title": "feat: a thing", "body": body, "checks": tuple(checks)}
    for item in dataclasses.fields(rivet_remind.PullSnapshot):
        if item.name in values or item.default is not dataclasses.MISSING:
            continue
        if item.default_factory is not dataclasses.MISSING:
            continue
        values[item.name] = NOW if "datetime" in str(item.type) else () if "tuple" in str(item.type) else (
            False if "bool" in str(item.type) else "")
    return rivet_remind.PullSnapshot(**values)


def view(name: str, conclusion: str) -> rivet_remind.CheckView:
    return rivet_remind.CheckView(name=name, conclusion=conclusion, url="", run_id="")


def decision(reason: str, checks=()) -> str:
    return rivet_remind.sticky_body(
        pull=pull(checks), reason=reason, now=NOW, state={}, urgent=False, rerunning=())


class ReplacedRuns(unittest.TestCase):
    ROLLUP = [row("Lint", 100, "CANCELLED"), row("Unit Shard", 100, "CANCELLED"),
              row("Lint", 101, "SUCCESS"), row("Unit Shard (1)", 101)]

    def test_no_card_or_chart_counts_a_replaced_run(self):
        self.assertEqual(rivet_charts.check_counts(self.ROLLUP), (1, 0, 1))
        self.assertEqual([r["name"] for r in rivet_charts._latest_rows(self.ROLLUP)], ["Lint", "Unit Shard (1)"])
        self.assertEqual([r["name"] for r in card._latest_rollup(self.ROLLUP)], ["Lint", "Unit Shard (1)"])

    def test_a_replaced_run_is_never_run_again(self):
        self.assertNotIn("Unit Shard", [c.name for c in rivet_remind._checks_from(self.ROLLUP)])


class DecisionCard(unittest.TestCase):
    def test_a_code_is_never_the_reason_a_person_reads(self):
        for reason in ("foreign-claim:do-not-merge", "human_route", "unknown", "try-cap", "held_for_owner_review"):
            body = decision(reason, [view("test", "SUCCESS")]).split("-->", 2)[-1]
            self.assertNotIn(reason, body)
            self.assertNotIn("because unknown", body)

    def test_an_unknown_reason_names_the_failing_check(self):
        body = decision("unknown", [view("test", "FAILURE"), view("lint", "SUCCESS")])
        self.assertIn("test failed", body)
        self.assertIn("Rerun failed checks", body)

    def test_no_rerun_advice_without_a_failing_check(self):
        for checks in ([view("test", "SUCCESS")], []):
            body = decision("ci never ran: starting CI is not allowed here", checks)
            self.assertNotIn("Rerun failed checks", body)
            self.assertNotIn("/rivet rerun", body)

    def test_a_reason_already_in_words_is_left_alone(self):
        self.assertIn("**Blocking:** waiting on review from a person", decision("waiting on review from a person"))


class StatusCard(unittest.TestCase):
    HOLD = {"reason": "held until the budget reset.", "releases": "the owner clears the hold on #7.",
            "review_by_text": "Jan 2"}

    def test_a_hold_reads_as_sentences_whatever_the_release_line_says(self):
        facts = rivet_note.Facts(repo="o/r", number=7, now=NOW, running=1)
        for releases in ("the owner clears the hold on #7.", "Ben"):
            text = card.note_text(outcome={"number": 7, "status": "skipped", "reason": "foreign-claim:do-not-merge"},
                                  facts=facts, hold={**self.HOLD, "releases": releases})
            self.assertIn("then remove the do-not-merge label.", text)
            for bad in (". removes", "..", ".,", "1 checks", "foreign-claim"):
                self.assertNotIn(bad, text)

    def test_a_stalled_card_gives_the_failing_check_as_its_reason(self):
        class Verdict:
            state, why, who, next_steps, headline = "rivet", (), "RIVET", (), ""

        facts = rivet_note.Facts(repo="o/r", number=7, now=NOW, failing=[rivet_note.Check("test", "https://x/1")])
        self.assertIn("**Failing:** [test](https://x/1)", rivet_note.render(Verdict(), facts))


if __name__ == "__main__":
    unittest.main()
