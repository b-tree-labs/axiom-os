"""A migration whose revision collides with main or another open pull request never lands (#2936).

Acceptance:
  MG-1  Two open pull requests add the same revision: the second to land is held and the
        collision is named with the rename to make; the first may land.
  MG-2  The hold releases itself: the other closes, or this one is renumbered.
  MG-3  A revision already on main, or a parent that is no longer main's head, is held and
        says which pull request moved it.
  MG-4  Anything that could not be read is "could not be checked", never "no collision".
  MG-5  Migration files are parsed, never imported; repositories with none cost nothing.
  MG-6  One that cannot land now (a draft, held, failing its checks, or waiting on a person)
        is not ahead of a ready one: it must not stop the whole chain.
  MG-7  One landing in a chain ends the pass for that chain.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from rivet_queue import Queue  # noqa: E402
from test_rivet_queue import GREEN, NOW, REPO, REQUIRED, config, fail, ok, pr, repo_gh, run  # noqa: E402

CHAIN = "src/pkg/chat/migrations/versions"


def rev(revision: str, down: str | None, extra: str = "") -> str:
    parent = f'"{down}"' if down else "None"
    return f'{extra}revision: str = "{revision}"\ndown_revision = {parent}\n'


MAIN = {"0002_b.py": rev("0002", None), "0003_c.py": rev("0003", "0002")}


class World:
    """Main's migration folder and each open pull request's changes to it."""

    def __init__(self, pulls: dict[int, dict[str, str]], main: dict[str, str] | None = None,
                 rows: dict[int, dict] | None = None, folder: str = CHAIN) -> None:
        self.folder = folder
        self.main = dict(MAIN if main is None else main)
        self.pulls = pulls
        self.rows = [pr(n, **(rows or {}).get(n, {})) for n in pulls]
        self.gh = repo_gh(self.rows)
        self.gh.add(r"^api graphql", self._tree)
        for number, files in pulls.items():
            self.gh.add(rf"^api repos/{REPO}/pulls/{number}/files",
                        ok("".join(f"added\t{folder}/{name}\t\n" for name in files)))
        self.gh.add(r"^api repos/octo/widgets/commits\?sha=main&path=", ok("c0ffee\n"))
        self.gh.add(r"^api repos/octo/widgets/commits/c0ffee/pulls", ok("41\n"))

    def _tree(self, args: list[str]):
        expr = next(a[2:] for a in args if a.startswith("e="))
        sha, _, folder = expr.partition(":")
        assert folder == self.folder
        files = self.main if sha == "mainsha" else self.pulls[int(sha.removeprefix("sha"))]
        entries = [{"name": n, "object": {"text": t, "isTruncated": False}} for n, t in files.items()]
        return ok({"data": {"repository": {"object": {"entries": entries}}}})

    def queue(self, focus: int | None = None, cfg=None, waits=lambda number: False) -> Queue:
        queue = Queue(
            self.gh, REPO, cfg or config(), now=NOW,
            required_reader=lambda base: REQUIRED,
            allowed=frozenset({"merge", "rerun", "update_branch"}),
            files={n: tuple(f"{self.folder}/{name}" for name in files)
                   for n, files in self.pulls.items() if focus in (None, n)},
            waits_for_person=waits,
        )
        queue.prepare(focus)
        return queue


def two() -> World:
    return World({7: {"0004_first.py": rev("0004", "0003")}, 9: {"0004_second.py": rev("0004", "0003")}})


class Collision(unittest.TestCase):
    def test_mg1_the_second_to_land_is_held_with_the_rename_named(self) -> None:
        queue = two().queue()
        self.assertNotIn(7, queue.excluded)
        self.assertEqual(queue.may_land(7, "sha7"), "")
        self.assertIn(9, queue.excluded)
        reason = queue.reasons[9]
        self.assertEqual(reason.kind, "held")
        for part in ("0004", "#7", "0004_second.py", "0005_second.py", 'revision = "0005"',
                     'down_revision = "0004"'):
            self.assertIn(part, reason.text)

    def test_mg2_renumbered_on_top_of_the_landed_one_it_lands(self) -> None:
        world = World({9: {"0005_second.py": rev("0005", "0004")}},
                      main={**MAIN, "0004_first.py": rev("0004", "0003")})
        queue = world.queue()
        self.assertNotIn(9, queue.excluded)
        self.assertEqual(queue.may_land(9, "sha9"), "")

    def test_mg2_the_other_closing_releases_it(self) -> None:
        queue = World({9: {"0004_second.py": rev("0004", "0003")}}).queue()
        self.assertEqual(queue.may_land(9, "sha9"), "")

    def test_mg3_a_revision_already_on_main_says_who_landed_it(self) -> None:
        queue = World({9: {"0004_second.py": rev("0004", "0003")}},
                      main={**MAIN, "0004_first.py": rev("0004", "0003")}).queue()
        self.assertIn("already on main", queue.reasons[9].text)
        self.assertIn("#41", queue.reasons[9].text)

    def test_mg3_a_parent_that_moved_says_which(self) -> None:
        queue = World({9: {"0009_mine.py": rev("0009", "0003")}},
                      main={**MAIN, "0004_first.py": rev("0004", "0003")}).queue()
        text = queue.reasons[9].text
        for part in ("0004_first.py", "#41", 'down_revision = "0004"'):
            self.assertIn(part, text)

    def test_mg6_a_draft_ahead_of_it_does_not_hold_it(self) -> None:
        world = World({7: {"0004_first.py": rev("0004", "0003")}, 9: {"0004_second.py": rev("0004", "0003")}},
                      rows={7: {"isDraft": True}})
        self.assertNotIn(9, world.queue().excluded)

    def test_mg6_one_failing_its_checks_holds_nobody(self) -> None:
        world = World({7: {"0004_first.py": rev("0004", "0003")}, 9: {"0004_second.py": rev("0004", "0003")}},
                      rows={7: {"statusCheckRollup": [*GREEN, run("ui-tests", "FAILURE", run_id=8)]}})
        queue = world.queue()
        self.assertEqual(queue.reasons[7].kind, "held")
        self.assertNotIn(9, queue.excluded)

    def test_mg6_one_waiting_on_a_person_holds_nobody_and_is_asked_only_on_a_clash(self) -> None:
        asked: list[int] = []
        queue = two().queue(waits=lambda n: asked.append(n) or True)
        self.assertNotIn(9, queue.excluded)
        self.assertEqual(asked, [7])
        asked.clear()
        World({9: {"0004_x.py": rev("0004", "0003")}}).queue(waits=lambda n: asked.append(n) or True)
        self.assertEqual(asked, [])

    def test_mg6_one_held_for_its_own_collision_holds_nobody(self) -> None:
        world = World({7: {"0003_dup.py": rev("0003", "0002")}, 9: {"0004_second.py": rev("0004", "0003")}})
        queue = world.queue()
        self.assertIn(7, queue.excluded)
        self.assertNotIn(9, queue.excluded)

    def test_mg1_a_report_on_one_pull_request_still_sees_the_others(self) -> None:
        world = two()
        world.gh.add(r"^pr list --repo octo/widgets --state open .*files", ok([
            {**row, "files": [{"path": f"{CHAIN}/{n}"} for n in world.pulls[row["number"]]]}
            for row in world.rows]))
        self.assertIn("#7", world.queue(focus=9).reasons[9].text)

    def test_mg7_a_landing_in_the_chain_ends_the_pass_for_it(self) -> None:
        world = two()
        queue = world.queue()
        queue.landed_numbers.append(9)
        self.assertIn("#9", queue.may_land(7, "sha7"))


class NeverNoCollisionByAccident(unittest.TestCase):
    def assert_unchecked(self, queue: Queue, number: int = 9) -> None:
        self.assertIn(number, queue.excluded)
        self.assertEqual(queue.reasons[number].kind, "queued")
        self.assertIn("could not be checked", queue.reasons[number].text)

    def test_mg4_main_unreadable(self) -> None:
        world = World({9: {"0004_x.py": rev("0004", "0003")}})
        world.gh.add(r"^api graphql", fail())
        self.assert_unchecked(world.queue())

    def test_mg4_the_file_list_unreadable(self) -> None:
        world = World({9: {"0004_x.py": rev("0004", "0003")}})
        world.gh.add(rf"^api repos/{REPO}/pulls/9/files", fail())
        self.assert_unchecked(world.queue())

    def test_mg4_the_other_pull_request_unreadable(self) -> None:
        world = two()
        world.gh.add(rf"^api repos/{REPO}/pulls/7/files", fail())
        self.assert_unchecked(world.queue())

    def test_mg4_a_revision_that_is_not_a_literal(self) -> None:
        queue = World({9: {"0004_x.py": "revision = make()\ndown_revision = '0003'\n"}}).queue()
        self.assert_unchecked(queue)

    def test_mg5_the_file_is_never_run(self) -> None:
        boom = "raise SystemExit('imported')\n"
        queue = World({9: {"0004_x.py": rev("0004", "0003", boom)}}).queue()
        self.assertEqual(queue.may_land(9, "sha9"), "")


class Layouts(unittest.TestCase):
    def test_mg5_no_migrations_costs_nothing(self) -> None:
        gh = repo_gh([pr(9)])
        queue = Queue(gh, REPO, config(), now=NOW, required_reader=lambda b: REQUIRED,
                      allowed=frozenset({"merge"}), files={9: ("src/a.py", "app/migrations/0001_django.py")})
        queue.prepare(None)
        self.assertEqual(queue.may_land(9, "sha9"), "")
        self.assertEqual(gh.ran(r"graphql|pulls/9/files|pr list .*files"), [])

    def test_mg5_a_configured_folder(self) -> None:
        world = World({9: {"b.py": rev("a1", None)}}, main={"a.py": rev("a1", None)}, folder="db/revs")
        self.assertNotIn(9, world.queue().excluded)
        queue = world.queue(cfg=config(migration_dirs=("db/revs",)))
        self.assertIn("already on main", queue.reasons[9].text)


if __name__ == "__main__":
    unittest.main()
