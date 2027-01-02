"""A draft that conflicts with main is refreshed when mechanical, or named once on its card (#2939).

Acceptance:
  DR-1  A CHANGELOG-only conflict is merged and pushed; the pull request stays a draft.
  DR-2  A code conflict pushes nothing and puts one line on the card: since when, which files.
  DR-3  A clean merge goes through the update-branch API, pinned to the head.
  DR-4  At most one refresh per head per 6 hours; never a force push, never marked ready.
  DR-5  Ready pull requests come first; held, read-only, forked and unreadable drafts are left.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rivet_drafts  # noqa: E402
from rivet_queue import Queue  # noqa: E402
from test_rivet_queue import NOW, REPO, REQUIRED, config, fail, ok, pr, repo_gh  # noqa: E402


def sh(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=a", "-c", "user.email=a@example.org", "-c", "commit.gpgsign=false",
         "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


class Origin:
    """A real repository: a base commit, then main and the draft's branch each change a file."""

    def __init__(self, name: str, *, on_main: str = "main side", on_draft: str = "draft side") -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        sh(self.root, "init", "-q", "-b", "main")
        self.commit(name, "# Log\n\nold\n", "base")
        sh(self.root, "checkout", "-q", "-b", "feat/9")
        self.head = self.commit(name, f"# Log\n\n{on_draft}\nold\n", "draft")
        sh(self.root, "checkout", "-q", "main")
        self.commit(name, f"# Log\n\n{on_main}\nold\n", "main", date="2026-12-07T10:00:00Z")
        sh(self.root, "config", "receive.denyCurrentBranch", "refuse")

    def commit(self, name: str, text: str, message: str, date: str = "2026-12-01T10:00:00Z") -> str:
        (self.root / name).write_text(text)
        sh(self.root, "add", name)
        subprocess.run(
            ["git", "-c", "user.name=a", "-c", "user.email=a@example.org", "-c", "commit.gpgsign=false",
             "commit", "-q", "-m", message],
            cwd=self.root, check=True, env={**os.environ, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date})
        return sh(self.root, "rev-parse", "HEAD")

    def tip(self) -> str:
        return sh(self.root, "rev-parse", "feat/9")


def draft(head: str, **over: object) -> dict:
    return pr(9, **{"isDraft": True, "mergeable": "CONFLICTING", "headRefName": "feat/9",
                    "headRefOid": head, **over})


class Drafts(unittest.TestCase):
    def run_queue(self, origin: Origin, rows: list[dict], *, cards: list | None = None, **kw: object):
        self.posted: list[dict] = []
        gh = repo_gh(rows)

        def post(args: list[str]):
            self.posted.append(json.loads(Path(args[args.index("--input") + 1]).read_text()))
            return ok({})

        gh.add(r"^api -X POST repos/octo/widgets/check-runs", post)
        gh.add(r"check-runs\?check_name=RIVET&filter=all", ok(cards or []))
        gh.add(r"update-branch", ok({}))
        queue = Queue(gh, REPO, kw.pop("cfg", config()), now=NOW, required_reader=lambda b: REQUIRED,
                      allowed=frozenset(kw.pop("allowed", {"merge", "update_branch"})), **kw)  # type: ignore[arg-type]
        queue.clone_url = str(origin.root)
        queue.prepare(None)
        return queue, gh

    def origin(self, name: str, **kw: str) -> Origin:
        made = Origin(name, **kw)
        self.addCleanup(made.tmp.cleanup)
        return made

    def test_dr1_a_changelog_conflict_is_merged_and_it_stays_a_draft(self) -> None:
        origin = self.origin("CHANGELOG.md")
        _, gh = self.run_queue(origin, [draft(origin.head)])
        tip = origin.tip()
        self.assertNotEqual(tip, origin.head)
        log = sh(origin.root, "show", f"{tip}:CHANGELOG.md")
        self.assertIn("main side", log)
        self.assertIn("draft side", log)
        self.assertNotIn("<<<<<<<", log)
        self.assertEqual(sh(origin.root, "rev-parse", f"{tip}^1"), origin.head)
        self.assertIn("Signed-off-by:", sh(origin.root, "log", "-1", "--format=%B", tip))
        self.assertEqual(gh.ran(r"pr ready|pr merge|--force"), [])
        self.assertEqual(self.posted[-1]["head_sha"], tip)

    def test_dr2_a_code_conflict_names_the_files_and_the_date(self) -> None:
        origin = self.origin("core.py")
        self.run_queue(origin, [draft(origin.head)])
        self.assertEqual(origin.tip(), origin.head)
        self.assertEqual([p["output"]["summary"] for p in self.posted],
                         ["Draft: conflicts with main since 2026-12-07: core.py"])

    def test_dr3_a_clean_merge_uses_update_branch(self) -> None:
        origin = self.origin("core.py", on_main="draft side")
        _, gh = self.run_queue(origin, [draft(origin.head)])
        self.assertEqual(len(gh.ran(rf"update-branch -f expected_head_sha={origin.head}")), 1)

    def test_dr3_a_configured_generated_file_takes_mains_copy(self) -> None:
        origin = self.origin("index.gen")
        self.run_queue(origin, [draft(origin.head)], cfg=config(generated_paths=("index.gen",)))
        text = sh(origin.root, "show", f"{origin.tip()}:index.gen")
        self.assertIn("main side", text)
        self.assertNotIn("draft side", text)

    def test_dr4_once_per_head_per_six_hours(self) -> None:
        origin = self.origin("core.py")
        line = "Draft: conflicts with main since 2026-12-07: core.py"
        recent = [{"summary": line, "at": (NOW - timedelta(hours=5)).isoformat()}]
        self.run_queue(origin, [draft(origin.head)], cards=recent)
        self.assertEqual(self.posted, [])
        old = [{"summary": line, "at": (NOW - timedelta(hours=7)).isoformat()}]
        self.run_queue(origin, [draft(origin.head)], cards=old)
        self.assertEqual(len(self.posted), 1)

    def test_dr4_the_push_is_plain(self) -> None:
        with self.assertRaises(ValueError):
            rivet_drafts.push_args("main", "main")
        self.assertEqual(rivet_drafts.push_args("feat/9", "main"), ["push", "--quiet", "origin", "HEAD:refs/heads/feat/9"])

    def test_dr5_left_alone(self) -> None:
        origin = self.origin("CHANGELOG.md")
        for label, rows, kw in (
            ("held label", [draft(origin.head, labels=[{"name": "hold"}])], {}),
            ("owner review", [draft(origin.head)], {"held_for_owner": frozenset({9})}),
            ("not allowed", [draft(origin.head)], {"allowed": {"merge"}}),
            ("read only", [draft(origin.head)], {"writes": False}),
            ("not conflicting", [draft(origin.head, mergeable="MERGEABLE")], {}),
            ("ready ones used the pass", [draft(origin.head)], {"cfg": config(update_per_pass=0)}),
        ):
            with self.subTest(label):
                self.run_queue(origin, rows, **kw)
                self.assertEqual((origin.tip(), self.posted), (origin.head, []))

    def test_dr5_a_fork_is_said_not_pushed(self) -> None:
        origin = self.origin("CHANGELOG.md")
        self.run_queue(origin, [draft(origin.head, isCrossRepository=True)])
        self.assertEqual(origin.tip(), origin.head)
        self.assertIn("fork", self.posted[0]["output"]["summary"])

    def test_dr5_unreadable_attempts_mean_no_attempt(self) -> None:
        origin = self.origin("CHANGELOG.md")
        gh = repo_gh([draft(origin.head)])
        gh.add(r"filter=all", fail())
        queue = Queue(gh, REPO, config(), now=NOW, required_reader=lambda b: REQUIRED,
                      allowed=frozenset({"update_branch"}))
        queue.clone_url = str(origin.root)
        queue.prepare(None)
        self.assertEqual(origin.tip(), origin.head)
        self.assertEqual(gh.ran(r"update-branch|-X POST"), [])


if __name__ == "__main__":
    unittest.main()
