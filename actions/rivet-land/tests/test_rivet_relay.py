"""The shared action reads an approval relayed from chat, and reminds once.

Acceptance:
  RL-1 With [chat_approval] live, a relay lifts the protected hold and the owner's own review
       request; off, it lifts nothing. It works with an installed package that lacks the fields.
  RL-2 A relay comment starts a landing pass and is never run as a /rivet command.
  RL-3 The owner is mentioned once per hold, told the way out, and again only for a new hold.
  RL-4 A mistake in [chat_approval] turns relays off, never the lander.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import rivet_relay  # noqa: E402
import rivet_remind  # noqa: E402

HEAD = "a" * 40
LIVE = rivet_relay.Policy(mode="live")


@dataclass(frozen=True)
class OldPull:
    """A pull request as an older installed package has it: no ``approval`` field."""

    number: int
    files: tuple[str, ...]
    pending_human_reviewers: tuple[str, ...] = ()


@dataclass(frozen=True)
class NewPull(OldPull):
    approval: str = ""
    approval_note: str = ""


def relayed(**more) -> str:
    now = datetime.now(UTC)
    return rivet_relay.render(
        {
            "v": 1,
            "repo": "o/r",
            "pr": 7,
            "head": HEAD,
            "at": (now - timedelta(hours=1)).isoformat(),
            "expires": (now + timedelta(hours=9)).isoformat(),
            "scope": ["src/auth/login.py"],
            "actions": [],
            "session": "S1",
            "record": "agr-1",
            "quote": "yes, land it",
            **more,
        }
    )


def client(body: str, files=("src/auth/login.py",)):
    def run(args):
        if args[:2] == ["pr", "view"]:
            row = {
                "labels": [],
                "commits": [{"oid": HEAD, "committedDate": "2026-01-01T00:00:00Z"}],
                "headRefOid": HEAD,
                "changedFiles": len(files),
                "title": "t",
                "headRefName": "b",
                "reviewDecision": "",
                "comments": [
                    {
                        "author": {"login": "octo"},
                        "body": body,
                        "createdAt": datetime.now(UTC).isoformat(),
                    }
                ],
            }
            return rivet_remind.Cmd(0, json.dumps(row), "")
        if "/files" in args[1]:
            return rivet_remind.Cmd(
                0, "\n".join(json.dumps({"filename": f, "patch": "+x"}) for f in files), ""
            )
        return rivet_remind.Cmd(0, "", "")

    return run


def clear(pull, body, rules=LIVE, **more):
    from axiom.extensions.builtins.release.lander.config import parse_config

    lander = parse_config(
        "human_paths_mode = \"replace\"\n[human_paths]\nsecurity = ['(^|/)auth(/|$)']\n"
    )
    [out], found = rivet_remind._clear_approved(
        client(body, **more), "o/r", [pull], lander, ("octo",), rules
    )
    return out, found.get(pull.number)


@pytest.mark.parametrize("kind", [OldPull, NewPull])
def test_rl1_a_relay_lifts_the_hold_with_an_older_package_too(kind):
    out, seen = clear(kind(7, ("src/auth/login.py",), ("octo", "ada")), relayed())
    assert (out.files, out.pending_human_reviewers, seen.how) == ((), ("ada",), "relayed")
    if kind is NewPull:
        assert out.approval.startswith("relayed from session S1")


def test_rl1_a_typed_approval_still_lifts_only_the_protected_hold():
    out, _ = clear(NewPull(7, ("src/auth/login.py",), ("ada",)), "Approved: read it")
    assert (out.files, out.pending_human_reviewers, out.approval) == (
        (),
        ("ada",),
        "typed by octo (comment)",
    )


def test_rl1_off_or_drifted_lifts_nothing_and_says_why():
    pull = NewPull(7, ("src/auth/login.py",))
    out, seen = clear(pull, relayed(), rules=rivet_relay.Policy())
    assert out == pull and "not turned on" in seen.why_not
    out, seen = clear(pull, relayed(), files=("src/auth/login.py", "src/auth/other.py"))
    assert out == pull and "src/auth/other.py" in seen.why_not


def test_rl2_a_relay_wakes_a_landing_pass_and_is_not_a_command(monkeypatch, tmp_path):
    from test_rivet_approval_wakes import START, _comment, _run

    assert rivet_remind.parse_command(relayed()) is None
    assert _run(monkeypatch, tmp_path, _comment(relayed())) == (0, [START])
    assert _run(monkeypatch, tmp_path, _comment(relayed(), who="stranger")) == (0, [])


@pytest.mark.parametrize(
    "path",
    [ACTION / "caller-example.yml", ACTION.parents[1] / ".github/workflows/rivet-lander.yml"],
)
def test_rl2_the_callers_start_a_job_for_a_relay(path):
    if not path.is_file():
        pytest.skip("not in the public copy")
    assert f"startsWith(github.event.comment.body, '{rivet_relay.TITLE}')" in path.read_text(
        encoding="utf-8"
    )


def _config(tmp_path, text=""):
    toml = tmp_path / "c.toml"
    toml.write_text(text, encoding="utf-8")
    return rivet_remind.load_reminder_config(toml, "octo")


def _days(tmp_path, reasons, text="") -> list[str]:
    """One pass a day; the reminders posted."""
    config = _config(tmp_path, text)
    rivet_remind.configure(
        owner="octo", issue_title=config.issue_title, marker=config.sticky_marker
    )
    start = datetime(2026, 1, 1, tzinfo=UTC)
    pull = rivet_remind._snapshot_from_row(
        {
            "number": 7,
            "title": "One test",
            "body": "",
            "headRefOid": HEAD,
            "createdAt": start.isoformat(),
            "updatedAt": start.isoformat(),
            "labels": [],
            "comments": [],
            "statusCheckRollup": [],
        }
    )
    posted = []
    for day, reason in enumerate(reasons):
        now = start + timedelta(days=day, hours=day)
        made = rivet_remind.decide_pull(
            pull=pull, outcome=rivet_remind.Outcome("escalated", reason), now=now, config=config
        )
        assert made.escalate and made.sticky
        posted += [made.fresh] if made.fresh else []
        pull = replace(
            pull,
            comments=(
                rivet_remind.CommentView(author="rivet[bot]", body=made.sticky, created_at=now),
            ),
        )
    return posted


def test_rl3_a_review_that_never_comes_is_one_reminder_not_eleven(tmp_path):
    posted = _days(tmp_path, ["waiting on ada"] * 11)
    assert len(posted) == 1
    assert (
        "/rivet merge" in posted[0]
        and "only reminder" in posted[0]
        and "chat session" not in posted[0]
    )


def test_rl3_a_new_hold_is_told_and_the_count_is_a_setting(tmp_path):
    assert len(_days(tmp_path, ["waiting on ada"] * 3 + ["protected:security"] * 3)) == 2
    assert len(_days(tmp_path, ["waiting on ada"] * 11, "[reminders]\nmax_reminders = 3\n")) == 3
    assert _days(tmp_path, ["waiting on ada"] * 5, "[reminders]\nmax_reminders = 0\n") == []


def test_rl3_the_way_out_names_chat_only_where_it_works(tmp_path):
    assert (
        "chat session"
        in _days(tmp_path, ["waiting on ada"] * 3, '[chat_approval]\nmode = "live"\n')[0]
    )


def test_rl4_a_bad_setting_turns_relays_off_and_nothing_else(tmp_path):
    assert not _config(tmp_path, '[chat_approval]\nmode = "yes please"\n').chat_approvals
