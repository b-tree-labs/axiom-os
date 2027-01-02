"""The action's ``owner`` input takes several GitHub logins.

RIVET has to keep working when one owner is away, so a repository can name more than one:
a comma-separated list, trimmed, deduplicated, matched case-insensitively. One login behaves
exactly as before, including the issue title, so an existing "needs" issue is still found.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import rivet_remind  # noqa: E402
from rivet_remind import (  # noqa: E402
    Cmd,
    CommentView,
    PullSnapshot,
    WaitingRow,
    _publish_issue,
    author_allowed,
    command_plan,
    configure,
    fresh_remind,
    load_reminder_config,
    owner_approvers,
    owners_of,
    remind_due,
)

NOW = datetime(2026, 10, 26, 21, 0, tzinfo=UTC)
SEVERAL = " octo-owner , Second-Owner,octo-owner ,, Third-Owner , second-owner"


def _config(owner: str = "", toml: str = ""):
    path = Path(tempfile.mkdtemp()) / "release-lander.toml"
    path.write_text(toml)
    return load_reminder_config(path, owner)


def _publish(config, existing: list[dict]) -> list[list[str]]:
    calls: list[list[str]] = []

    def client(args: list[str]) -> Cmd:
        calls.append(args)
        if args[:2] == ["issue", "list"]:
            return Cmd(0, json.dumps(existing), "")
        return Cmd(0, "", "")

    row = WaitingRow(7, "t", "https://x/7", 60, False, "protected:deploy")
    _publish_issue(client, "o/r", [row], config, NOW)
    return calls


def _drop_body_file(argv: list[str]) -> list[str]:
    at = argv.index("--body-file")
    return argv[:at] + argv[at + 2 :]


def _pull() -> PullSnapshot:
    return PullSnapshot(
        number=42,
        title="t",
        body="b",
        url="https://github.com/o/r/pull/42",
        labels=(),
        files=(),
        created_at=NOW - timedelta(hours=30),
        head_sha="abc123",
        author="someone",
        checks=(),
        comments=(),
    )


class _Configured(unittest.TestCase):
    """Each test sets the module's owner; put back an unconfigured module afterwards."""

    def tearDown(self) -> None:
        configure(owner="")

    def use(self, config) -> None:
        configure(
            owner=config.assignee, issue_title=config.issue_title, marker=config.sticky_marker
        )


class SingleOwnerUnchangedTest(_Configured):
    def test_single_owner_behaves_exactly_as_before(self) -> None:
        config = _config("octo-owner")
        self.use(config)
        self.assertEqual(config.assignee, "octo-owner")
        self.assertEqual(config.owners, ("octo-owner",))
        self.assertEqual(config.issue_title, "RIVET: needs octo-owner")
        self.assertEqual(rivet_remind.ASSIGNEE, "octo-owner")
        self.assertEqual(rivet_remind.ISSUE_TITLE, "RIVET: needs octo-owner")
        self.assertTrue(author_allowed("Octo-Owner"))
        self.assertFalse(author_allowed("someone-else"))
        self.assertTrue(fresh_remind(_pull(), "x", NOW).startswith("@octo-owner this pull request"))
        hold = command_plan(("hold", "dns"), author="Octo-Owner", number=42, repo="o/r", state={})
        self.assertIn("Releases: octo-owner\n", hold[1][-1])
        created = _publish(config, [])
        self.assertEqual(
            _drop_body_file(created[-1]),
            [
                "issue",
                "create",
                "--repo",
                "o/r",
                "--title",
                "RIVET: needs octo-owner",
                "--assignee",
                "octo-owner",
            ],
        )
        edited = _publish(
            config, [{"number": 3, "title": "RIVET: needs octo-owner", "state": "OPEN"}]
        )
        self.assertEqual(
            _drop_body_file(edited[-1]),
            ["issue", "edit", "3", "--repo", "o/r", "--add-assignee", "octo-owner"],
        )


class OwnerListTest(_Configured):
    def test_the_list_is_trimmed_deduplicated_and_keeps_the_first_spelling(self) -> None:
        self.assertEqual(owners_of(SEVERAL), ("octo-owner", "Second-Owner", "Third-Owner"))
        self.assertEqual(owners_of(""), ())
        self.assertEqual(owners_of(" , "), ())
        config = _config(SEVERAL)
        self.assertEqual(config.owners, ("octo-owner", "Second-Owner", "Third-Owner"))
        self.assertEqual(config.assignee, "octo-owner,Second-Owner,Third-Owner")

    def test_every_owner_is_assigned_the_needs_issue(self) -> None:
        config = _config(SEVERAL)
        created = _drop_body_file(_publish(config, [])[-1])
        self.assertEqual(
            created,
            [
                "issue",
                "create",
                "--repo",
                "o/r",
                "--title",
                "RIVET: needs octo-owner",
                "--assignee",
                "octo-owner",
                "--assignee",
                "Second-Owner",
                "--assignee",
                "Third-Owner",
            ],
        )
        existing = [{"number": 3, "title": "RIVET: needs octo-owner", "state": "OPEN"}]
        edited = _drop_body_file(_publish(config, existing)[-1])
        self.assertEqual(
            edited,
            [
                "issue",
                "edit",
                "3",
                "--repo",
                "o/r",
                "--add-assignee",
                "octo-owner",
                "--add-assignee",
                "Second-Owner",
                "--add-assignee",
                "Third-Owner",
            ],
        )

    def test_the_issue_title_is_keyed_to_the_first_owner_so_an_old_issue_is_found(self) -> None:
        config = _config(SEVERAL)
        self.use(config)
        self.assertEqual(config.issue_title, "RIVET: needs octo-owner")
        self.assertEqual(rivet_remind.ISSUE_TITLE, "RIVET: needs octo-owner")
        existing = [{"number": 9, "title": "RIVET: needs octo-owner", "state": "OPEN"}]
        calls = _publish(config, existing)
        self.assertNotIn("create", [c[1] for c in calls if c[0] == "issue"])
        self.assertIn(["issue", "edit", "9"], [c[:3] for c in calls])

    def test_commands_from_any_owner_are_honoured_and_nobody_elses(self) -> None:
        self.use(_config(SEVERAL))
        for login in ("octo-owner", "second-owner", "THIRD-OWNER"):
            self.assertTrue(author_allowed(login), login)
            plan = command_plan(("merge", ""), author=login, number=42, repo="o/r", state={})
            self.assertEqual(plan[0][:3], ["pr", "merge", "42"])
        self.assertFalse(author_allowed("someone-else"))
        self.assertFalse(author_allowed(""))
        self.assertEqual(
            command_plan(("merge", ""), author="someone-else", number=42, repo="o/r", state={}), []
        )
        self.assertTrue(author_allowed("second-owner", allowed="octo-owner, Second-Owner"))

    def test_a_command_records_the_owner_who_gave_it(self) -> None:
        self.use(_config(SEVERAL))
        hold = command_plan(("hold", "dns"), author="second-owner", number=42, repo="o/r", state={})
        self.assertIn("Releases: Second-Owner\n", hold[1][-1])
        exempt = command_plan(
            ("exempt", "why"), author="Third-Owner", number=42, repo="o/r", state={}
        )
        self.assertIn("Requested-by: Third-Owner\n", exempt[1][-1])
        option = command_plan(
            ("option", "2"),
            author="second-owner",
            number=42,
            repo="o/r",
            state={"options": {"2": "hold"}},
        )
        self.assertIn("Second-Owner selected hold", option[1][-1])

    def test_a_reply_from_any_owner_counts(self) -> None:
        state = {"last_reminded": (NOW - timedelta(hours=30)).isoformat()}
        reply = (CommentView("looking", "second-owner", NOW - timedelta(hours=2), 5),)
        self.assertFalse(
            remind_due(state, reply, NOW, hours=24, assignee="octo-owner,Second-Owner")
        )
        stranger = (CommentView("hi", "someone-else", NOW - timedelta(hours=2), 6),)
        self.assertTrue(
            remind_due(state, stranger, NOW, hours=24, assignee="octo-owner,Second-Owner")
        )

    def test_the_reminder_mentions_every_owner(self) -> None:
        self.use(_config(SEVERAL))
        text = fresh_remind(_pull(), "x", NOW)
        self.assertTrue(text.startswith("@octo-owner @Second-Owner @Third-Owner this pull request"))

    def test_every_owner_counts_as_an_approver(self) -> None:
        config = _config(SEVERAL)

        class Lander:
            approvers = ("release-approver", "second-owner")

        self.assertEqual(
            owner_approvers(config, Lander()),
            ("octo-owner", "Second-Owner", "Third-Owner", "release-approver"),
        )
        self.assertEqual(owner_approvers(_config("octo-owner"), object()), ("octo-owner",))

    def test_the_reminders_assignee_key_takes_the_same_list(self) -> None:
        config = _config("", '[reminders]\nassignee = "octo-owner, Second-Owner ,octo-owner"\n')
        self.assertEqual(config.owners, ("octo-owner", "Second-Owner"))
        self.assertEqual(config.issue_title, "RIVET: needs octo-owner")
        self.assertEqual(
            _config("third-owner", '[reminders]\nassignee = "octo-owner"\n').owners,
            ("third-owner",),
        )


class DocumentedTest(unittest.TestCase):
    def test_the_input_readme_and_caller_example_describe_the_list(self) -> None:
        action = (ACTION / "action.yml").read_text(encoding="utf-8")
        start = action.index("  owner:\n")
        described = action[start : action.index("required: true", start)]
        self.assertIn("comma-separated", described)
        self.assertIn("first", described)
        readme = (ACTION / "README.md").read_text(encoding="utf-8")
        row = next(line for line in readme.splitlines() if line.startswith("| `owner` |"))
        self.assertIn("comma-separated", row)
        self.assertIn("first", row)
        caller = (ACTION / "caller-example.yml").read_text(encoding="utf-8")
        self.assertIn("comma-separated", caller)


if __name__ == "__main__":
    unittest.main()
