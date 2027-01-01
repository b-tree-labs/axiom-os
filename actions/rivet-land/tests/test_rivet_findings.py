"""A review that found something stops the landing until the code answers it.

Acceptance:
  RF-1  The verdict at the top of a review is read as block, pass or nothing. The word in the
        middle of a review, or no verdict, is nothing.
  RF-2  A green pull request with a blocking verdict is held and the reason names the review;
        plain comments, passing verdicts and people who cannot write here hold nothing.
  RF-3  It clears by itself: a newer passing review by the same person, or a change to the code
        the review names. Another file, or only new line numbers from a merge, clears nothing.
  RF-5  A finding that needed no change to the named code (the review was wrong, a test was
        missing) is answered by anyone who can write, in a newer passing review that links it.
  RF-6  An organization owner whose membership is private counts: GitHub shows an app a stranger,
        so RIVET asks what they may do here. Someone who cannot write still counts for nothing.
  RF-4  What cannot be read never lands and is never called fixed. The setting turns it off.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from rivet_findings import named, newest, verdict  # noqa: E402
from test_rivet_queue import FakeGh, config, fail, make_queue, ok, pr, repo_gh  # noqa: E402

BLOCK = "**Verdict: fix before merge**\n\n`src/upload.py:40` drops the last row."


def review(body: str = BLOCK, *, by: str = "lee", at: str = "2026-12-14T10:00:00Z", state: str = "COMMENTED",
           commit: str = "old", role: str = "MEMBER") -> dict:
    return {"user": {"login": by}, "body": body, "submitted_at": at, "state": state, "commit_id": commit,
            "author_association": role, "html_url": "https://github.com/octo/widgets/pull/1#review"}


def patch(name: str, text: str, line: int = 1) -> dict:
    return {"filename": name, "patch": f"@@ -{line},2 +{line},2 @@ def f():\n{text}"}


def world(reviews: list[dict], *, before: list[dict] | None = None, now: list[dict] | None = None) -> FakeGh:
    gh = repo_gh([pr(1)])
    gh.add(r"pulls/1/reviews", ok(reviews))
    gh.add(r"compare/main\.\.\.old", ok({"files": before or [patch("src/upload.py", "+a"), patch("src/other.py", "+x")]}))
    gh.add(r"pulls/1/files", ok(now or [patch("src/upload.py", "+a"), patch("src/other.py", "+x")]))
    return gh


def held(gh: FakeGh, cfg=None) -> str:
    queue = make_queue(gh, cfg)
    queue.prepare(None)
    found = queue.reasons.get(1)
    return f"{found.kind}: {found.text}" if found else ""


class Verdicts(unittest.TestCase):
    """RF-1."""

    def test_rf1_blocking(self) -> None:
        for text in (BLOCK, "# Review\n\n## Verdict: **fix before merge**\n", "**Verdict: Block.**\nThis can't merge.",
                     "**Verdict: fix before merge.** The design is sound", "Verdict: request changes", "Verdict: needs work",
                     "**Verdict: not approved, do not merge**", "Verdict: two changes needed before landing",
                     "Fix before merge. The turn id is wrong.", "**Fix before merge**\n\n1. x", "## Review: fix before merge\n\nSolid",
                     "Verdict: fine with nits (one must-fix)"):
            self.assertEqual(verdict(text), "block", text)

    def test_rf1_passing(self) -> None:
        for text in ("**Verdict: fine with nits (would merge).**", "Verdict: approve", "Verdict: LGTM",
                     "Verdict: nothing to fix before merge", "**Verdict:** good to go", "Verdict: no blockers",
                     "Fine with nits. All four must-fixes from last time are in.", "Verdict: clean.",
                     "Verdict: **fine with nits** (one test gap to close before the next merge)",
                     "Verdict: fix before merge (description only). The code is fine"):
            self.assertEqual(verdict(text), "pass", text)

    def test_rf1_nothing(self) -> None:
        for text in ("", "Please fix this before merge", "Verdict: see below", "x" * 1600 + "\nVerdict: block"):
            self.assertEqual(verdict(text), "", text[:30])

    def test_rf1_files_a_review_names(self) -> None:
        files = ["src/app/rx/[id].tsx", "src/upload.py", "src/rx-sheet.ts"]
        self.assertEqual(named(r"rx/\[id\].tsx:97 and **rx-sheet.ts:404-411**, `load.py`", files),
                         {"src/app/rx/[id].tsx", "src/rx-sheet.ts"})


class Landing(unittest.TestCase):
    def test_rf2_a_blocking_verdict_holds(self) -> None:
        text = held(world([review()]))
        self.assertIn('held: @lee\'s review says "fix before merge": https://github.com/octo/widgets/pull/1#review', text)

    def test_rf2_these_hold_nothing(self) -> None:
        for rows in ([], [review("Nice.")], [review("Verdict: would merge")], [review(role="NONE")], [review(role="CONTRIBUTOR")]):
            self.assertEqual(held(world(rows)), "")

    def test_rf3_a_newer_review_by_the_same_person_decides(self) -> None:
        later = "2026-12-14T11:00:00Z"
        self.assertEqual(held(world([review(), review("Verdict: would merge", at=later)])), "")
        self.assertEqual(held(world([review(), review("", at=later, state="APPROVED")])), "")
        self.assertIn("held", held(world([review(), review("Verdict: would merge", at=later, by="kim")])))
        self.assertIn("held", held(world([review("Verdict: would merge"), review(at=later)])))
        self.assertIn("held", held(world([review(), review("Thanks!", at=later)])))

    def test_rf3_only_the_named_code_answers_it(self) -> None:
        other = patch("src/other.py", "+x")
        self.assertEqual(held(world([review()], now=[patch("src/upload.py", "+fixed"), other])), "")
        self.assertIn("held", held(world([review()], now=[patch("src/upload.py", "+a"), patch("src/other.py", "+y")])))
        self.assertIn("held", held(world([review()], now=[patch("src/upload.py", "+a", line=90), other])))
        self.assertEqual(held(world([review("Verdict: block. It is slow.")], now=[patch("src/upload.py", "+a")])), "")

    def test_rf3_a_review_of_the_newest_commit_is_not_answered(self) -> None:
        gh = world([review(commit=pr(1)["headRefOid"])], now=[patch("src/upload.py", "+fixed")])
        self.assertIn("held", held(gh))
        self.assertFalse(gh.ran(r"compare/"))

    def test_rf5_a_passing_review_that_links_the_finding_answers_it(self) -> None:
        later, link = "2026-12-14T11:00:00Z", review()["html_url"]
        passes = f"Verdict: clean. Answers {link}: the row is kept by the caller."
        self.assertEqual(held(world([review(), review(passes, at=later, by="kim")])), "")
        self.assertEqual(held(world([review(), review(f"See {link}", at=later, by="kim", state="APPROVED")])), "")
        for other in (review(passes, at="2026-12-14T09:00:00Z", by="kim"), review(passes, at=later, by="kim", role="NONE"),
                      review(f"Verdict: block. {link} is right", at=later, by="kim"), review(f"I read {link}", at=later, by="kim"),
                      review(passes.replace(link, link + "7"), at=later, by="kim")):
            self.assertIn("@lee", held(world([review(), other])), other["body"])

    def test_rf4_unreadable_never_lands(self) -> None:
        gh = world([])
        gh.add(r"pulls/1/reviews", fail("HTTP 502"))
        self.assertIn("could not be read", held(gh))
        gh = world([review()], now=[patch("src/upload.py", "+fixed")])
        gh.add(r"compare/main\.\.\.old", fail("HTTP 404"))
        self.assertIn("held", held(gh))

    def test_rf4_the_setting_turns_it_off(self) -> None:
        self.assertEqual(held(world([review()]), config(review_findings=False)), "")


class Reviewers(unittest.TestCase):
    def test_each_reviewers_newest_word_counts(self) -> None:
        both = newest([review(), review(by="kim"), review("Verdict: approve", by="kim", at="2026-12-14T12:00:00Z")])
        self.assertEqual([f.by for f in both], ["lee"])


class PrivateMembers(unittest.TestCase):
    """RF-6."""

    def answered_by(self, permission: str | None) -> str:
        link = "https://github.com/octo/widgets/pull/1#review"
        gh = world([review(), review(f"Verdict: would merge. Answers {link}.", by="kim", role="NONE", at="2026-12-14T11:00:00Z")])
        if permission:
            gh.add(r"collaborators/kim/permission", ok({"permission": permission}))
        else:
            gh.add(r"collaborators/kim/permission", fail("Not Found"))
        return held(gh)

    def test_rf6_a_private_owner_answers_a_finding(self) -> None:
        self.assertEqual(self.answered_by("admin"), "")
        self.assertEqual(self.answered_by("write"), "")

    def test_rf6_a_stranger_or_an_unreadable_answer_does_not(self) -> None:
        for permission in ("read", "none", None):
            self.assertIn("held", self.answered_by(permission))

    def test_rf6_a_private_owners_own_finding_holds(self) -> None:
        gh = world([review(by="kim", role="CONTRIBUTOR")])
        gh.add(r"collaborators/kim/permission", ok({"permission": "admin"}))
        self.assertIn("held", held(gh))


if __name__ == "__main__":
    unittest.main()
