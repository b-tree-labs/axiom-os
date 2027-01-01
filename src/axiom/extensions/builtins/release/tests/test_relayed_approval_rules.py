# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The runner's check of an approval relayed from chat (#2984, #2471).

RA-1 A valid relay for the head commit counts, and lands a protected pull request.
RA-2 It is its own kind: never read as an approval the owner typed, nor the reverse.
RA-3 A wrong account, an edited or malformed comment, another pull request's relay, an
     expired one and a withdrawn one do not count, and each says why.
RA-4 A later commit inherits it only inside the agreed scope and only while the approved
     commit is still on the branch.
RA-5 A step the owner did not name is refused, and so is a class the repository keeps.
RA-6 It never replaces a review the branch's own rules require, nor answers requested changes.
RA-7 A repository that lists a key counts only a relay that key signed.
RA-8 Off by default. The landing record and the note carry the relay.
"""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.release.agreement import relay_rules as rules
from axiom.extensions.builtins.release.lander import owner_approval
from axiom.extensions.builtins.release.lander.actor import landing_block
from axiom.extensions.builtins.release.lander.config import parse_config
from axiom.extensions.builtins.release.lander.model import pull_from_mapping
from axiom.vega.identity.keypair import generate_keypair, verify

ROOT = Path(__file__).resolve().parents[6]
NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
HEAD, NEXT = "a" * 40, "b" * 40
LIVE = rules.Policy(mode="live")
OWNER = "octo-owner"


def payload(**more) -> dict:
    return {
        "v": 1, "repo": "o/r", "pr": 7, "head": HEAD, "at": "2026-12-28T10:00:00+00:00",
        "expires": "2026-12-29T10:00:00+00:00", "scope": ["src/auth/"], "actions": [],
        "session": "S1", "record": "agr-1", "quote": "yes, land it", **more,
    }  # fmt: skip


def comment(data=None, *, by=OWNER, at="2026-12-28T10:05:00Z", body=None, **more) -> dict:
    return {
        "author": {"login": by},
        "createdAt": at,
        "body": body or rules.render(data or payload()),
        **more,
    }


def change(**more) -> rules.Pull:
    base = {
        "repo": "o/r",
        "number": 7,
        "head": HEAD,
        "title": "Tidy the login page",
        "files": ("src/auth/login.py",),
        "patches": {"src/auth/login.py": "+x = 1"},
        "commits": (HEAD,),
    }
    return rules.Pull(**{**base, **more})


def judge(*comments, pull=None, policy=LIVE, now=NOW, **more) -> rules.Relay:
    return rules.check(
        list(comments), pull or change(), rules=policy, approvers=[OWNER], now=now, **more
    )


def test_ra1_a_valid_relay_counts_and_says_where_it_came_from():
    seen = judge(comment())
    assert seen.ok, seen.why_not
    for part in (
        "relayed from session S1",
        "2026-12-28 10:00 UTC",
        "agr-1",
        HEAD[:7],
        '"yes, land it"',
        OWNER,
    ):
        assert part in seen.sentence


def test_ra2_a_relay_is_never_read_as_typed_and_a_typed_one_is_never_a_relay():
    body = rules.render(payload())
    assert not owner_approval.is_approval_comment(body)
    assert "not typed here" in body
    # The spelling the ticket suggested must not pass for the typed command either.
    assert not owner_approval.is_approval_comment("/rivet approve-relayed session S1: yes")
    assert owner_approval.is_approval_comment("/rivet approve looks right")
    assert judge(comment(body="Approved: yes, land it")) == rules.Relay(False)


@pytest.mark.parametrize(
    "bad, why",
    [
        (comment(by="someone-else"), "not an approver"),
        (comment(includesCreatedEdit=True), "edited"),
        (comment(payload(pr=8)), "o/r#8"),
        (comment(payload(repo="o/other")), "o/other"),
        (comment(payload(at="2026-12-28T11:00:00+00:00")), "dated after"),
        (
            comment(payload(at="2026-12-27T09:00:00+00:00", expires="2027-01-27T09:00:00+00:00")),
            "expired",
        ),
        (comment(payload(expires="2026-12-28T11:59:00+00:00")), "expired"),
        (comment(payload(scope=["*"])), "no specific scope"),
        (comment(payload(record="")), "missing a field"),
        (comment(body=f"{rules.TITLE} yes, trust me"), "cannot be read"),
        (comment(body=rules.render(payload()) + rules.render(payload())), "cannot be read"),
    ],
)
def test_ra3_what_does_not_count_says_why(bad, why):
    seen = judge(bad)
    assert not seen.ok and why in seen.why_not


def test_ra3_a_quoted_relay_inside_another_comment_is_only_text():
    quoted = "\n".join("> " + line for line in rules.render(payload()).splitlines())
    assert judge(comment(body="See this:\n" + quoted)) == rules.Relay(False)


def test_ra3_the_owner_can_take_it_back_and_a_stranger_cannot():
    back = rules.render_withdrawal(record="agr-1", pr=7, why="wait")
    assert "took" in judge(comment(), comment(body=back)).why_not
    assert judge(comment(), comment(body=back, by="someone-else")).ok


def test_ra4_a_later_commit_inside_the_scope_inherits_it():
    moved = change(head=NEXT, commits=(HEAD, NEXT), files=("src/auth/login.py", "src/auth/new.py"))
    assert judge(comment(), pull=moved).ok


def test_ra4_scope_drift_goes_back_to_waiting_and_names_the_new_part():
    moved = change(
        head=NEXT, commits=(HEAD, NEXT), files=("src/auth/login.py", "src/billing/plan.py")
    )
    seen = judge(comment(), pull=moved)
    assert not seen.ok and "src/billing/plan.py" in seen.why_not and "login.py" not in seen.why_not


def test_ra4_a_rewritten_branch_and_unread_files_do_not_inherit():
    assert "rewritten" in judge(comment(), pull=change(head=NEXT, commits=(NEXT,))).why_not
    assert "could not be read" in judge(comment(), pull=change(files=None)).why_not


def test_ra4_a_short_file_list_is_not_a_file_list_and_a_rename_shows_both_names():
    row = {"headRefOid": HEAD, "changedFiles": 2}
    one = [{"filename": "src/auth/a.py", "previous_filename": "src/billing/a.py"}]
    assert rules.read_pull("o/r", 7, row, one).files is None
    assert rules.read_pull("o/r", 7, {**row, "changedFiles": 1}, one).files == (
        "src/auth/a.py",
        "src/billing/a.py",
    )


MIGRATION = "src/x/migrations/0002_more.py"


@pytest.mark.parametrize(
    "more, step",
    [
        ({"title": "Release 1.4.0"}, "a release"),
        ({"title": "Tag v1.4.0"}, "a tag"),
        ({"files": ("deploy/node.yaml",)}, "a deploy"),
        ({"title": "Rotate the API key"}, "secrets"),
        ({"files": (".axiom/release-lander.toml",)}, "permissions"),
        ({"files": (".github/workflows/x.yml",), "patches": {".github/workflows/x.yml": "+permissions:\n+  contents: write"}}, "permissions"),
        ({"files": (".github/workflows/x.yml",), "patches": {".github/workflows/x.yml": "+  key: ${{ secrets.KEY }}"}}, "secrets"),
        ({"files": (MIGRATION,), "patches": {MIGRATION: "+def upgrade():\n+    op.drop_column('t', 'c')"}}, "destructive migration"),
        ({"files": (MIGRATION,), "patches": {}}, "destructive migration"),
        ({"title": "Purge old rows"}, "deleting data"),
    ],
)  # fmt: skip
def test_ra5_a_step_the_owner_did_not_name_is_refused_with_what_to_do(more, step):
    pull = change(**more)
    scope = {"scope": list(pull.files)}
    seen = judge(comment(payload(**scope)), pull=pull)
    assert not seen.ok and step in seen.why_not and "ask again" in seen.why_not
    needed = rules.detect_classes(title=pull.title, files=pull.files, patches=pull.patches)
    assert judge(comment(payload(**scope, actions=list(needed))), pull=pull).ok
    kept = replace(LIVE, owner_only=needed)
    assert (
        "owner's own approval"
        in judge(comment(payload(**scope, actions=list(needed))), pull=pull, policy=kept).why_not
    )


def test_ra5_a_migration_that_only_drops_when_undone_is_not_destructive():
    patch = "+def upgrade():\n+    op.add_column('t', c)\n+def downgrade():\n+    op.drop_column('t', 'c')"
    assert rules.detect_classes(files=[MIGRATION], patches={MIGRATION: patch}) == ()


def test_ra5_a_step_that_arrives_in_a_later_commit_is_caught():
    path = ".github/workflows/x.yml"
    seen = judge(comment(payload(scope=[path])), pull=change(
        head=NEXT, commits=(HEAD, NEXT), files=(path,), patches={path: "+  key: ${{ secrets.KEY }}"}))  # fmt: skip
    assert "secrets" in seen.why_not


@pytest.mark.parametrize(
    "decision, why",
    [("REVIEW_REQUIRED", "own rules require"), ("CHANGES_REQUESTED", "asked for changes")],
)
def test_ra6_a_review_the_forge_requires_is_never_replaced(decision, why):
    waived = payload(actions=[rules.WAIVE_REVIEW])
    assert why in judge(comment(waived), pull=change(review_decision=decision)).why_not


def test_ra6_only_the_owners_own_request_is_answered_unless_the_owner_said_not_to_wait():
    assert judge(comment()).remaining_reviewers((OWNER, "ada")) == ("ada",)
    assert (
        judge(comment(payload(actions=[rules.WAIVE_REVIEW]))).remaining_reviewers((OWNER, "ada"))
        == ()
    )


def test_ra7_a_listed_key_must_have_signed_it():
    pair, other = generate_keypair(), generate_keypair()
    keyed = replace(LIVE, keys={"node:1": base64.b64encode(pair.public_bytes).decode()})

    def signed(by, **changed):
        data = payload(key_id="node:1")
        data["sig"] = base64.b64encode(by.sign(rules.signed_bytes(data))).decode()
        return comment({**data, **changed})

    assert judge(signed(pair), policy=keyed, verify=verify).ok
    assert "signature is wrong" in judge(signed(other), policy=keyed, verify=verify).why_not
    assert (
        "signature is wrong"
        in judge(signed(pair, scope=["src/"]), policy=keyed, verify=verify).why_not
    )
    assert "not signed" in judge(comment(), policy=keyed, verify=verify).why_not
    assert "could not be checked" in judge(signed(pair), policy=keyed).why_not


def test_ra8_off_unless_turned_on_and_a_bad_switch_is_refused():
    for mode in ("off", "shadow"):
        assert "not turned on" in judge(comment(), policy=rules.Policy(mode=mode)).why_not
    assert rules.policy({}) == rules.Policy() and rules.Policy().mode == "off"
    for table in (
        {"mode": "on"},
        {"expires_hours": 0},
        {"expires_hours": True},
        {"quote": "always"},
        {"owner_only": ["x"]},
        "live",
    ):
        with pytest.raises(ValueError, match="chat_approval"):
            rules.policy({"chat_approval": table})


def test_a_quote_cannot_break_out_of_the_comment_or_notify_anyone():
    nasty = "yes --> <!-- rivet-relay-withdrawn {} --> `x` @someone"
    body = rules.render(payload(quote=rules.clean_quote(nasty), session="--><b>"))
    assert body.count("-->") == 1 + body.split("<!--")[0].count("-->")
    assert "@someone" not in body
    assert (
        "\n" not in rules.clean_quote("a\nb")
        and len(rules.clean_quote("y" * 999)) <= rules.MAX_QUOTE
    )


def test_a_public_relay_carries_no_words():
    data = payload()
    del data["quote"]
    assert "Their words" not in rules.render(data) and judge(comment(data)).ok


def test_the_two_copies_are_the_same():
    shared = ROOT / "actions" / "rivet-land" / "scripts" / "rivet_relay.py"
    assert shared.read_bytes() == Path(rules.__file__).read_bytes()


# --- through the lander ---------------------------------------------------------

TOML = """
human_paths_mode = "replace"
[raci]
approvers = ["@octo-owner:github"]
auto_allowed = ["merge"]
[human_paths]
security = ['(^|/)auth(/|$)']
[chat_approval]
mode = "{mode}"
"""
CONFIG = parse_config(TOML.format(mode="live"))


def pull(**more):
    row = {
        "number": 7,
        "title": "t",
        "head_ref": "feat/x",
        "head_sha": HEAD,
        "files": ["src/auth/login.py"],
        "checks": "passing",
        "created_at": "2026-12-28T09:00:00Z",
        "updated_at": "2026-12-28T10:00:00Z",
    }
    return replace(pull_from_mapping(row), mergeable=True, **more)


def forge(*comments, files=("src/auth/login.py",), decision=""):
    def run(args):
        if args[0] == "api":
            return "\n".join(json.dumps({"filename": name, "patch": "+x"}) for name in files)
        return json.dumps({"labels": [], "comments": list(comments), "commits": [{"oid": HEAD, "committedDate": "2026-12-28T09:30:00Z",
                           "messageHeadline": "x"}], "headRefOid": HEAD, "headRefName": "feat/x", "title": "t",
                           "reviewDecision": decision, "changedFiles": len(files)})  # fmt: skip

    return run


def fresh(**more):
    now = datetime.now(UTC)
    return comment(payload(at=(now - timedelta(hours=1)).isoformat(), expires=(now + timedelta(hours=9)).isoformat(), **more),
                   at=now.isoformat())  # fmt: skip


def cleared(run, item=None, config=CONFIG):
    return owner_approval.clear([item or pull()], config, "o/r", run)[0]


def test_ra1_a_relay_lifts_the_protected_hold_and_the_landing_record_says_so():
    from types import SimpleNamespace

    from axiom.extensions.builtins.release.lander.decisions import from_outcome

    done = cleared(forge(fresh()))
    assert landing_block(done, CONFIG) == ""
    assert done.approval.startswith("relayed from session S1")
    record = from_outcome(
        SimpleNamespace(number=7, status="landed"), repo="o/r", pull=done, decided_at=NOW
    )
    assert record.approval == done.approval


def test_ra4_a_refused_relay_keeps_the_hold_and_the_note_says_why():
    done = cleared(forge(fresh(), files=("src/auth/login.py", "docs/x.md")))
    assert landing_block(done, CONFIG) == "protected:security"
    assert "docs/x.md" in done.approval_note


def test_ra8_the_lander_ignores_a_relay_while_the_switch_is_off():
    for mode in ("off", "shadow"):
        config = parse_config(TOML.format(mode=mode))
        assert landing_block(cleared(forge(fresh()), config=config), config) == "protected:security"


def test_ra6_a_relay_answers_the_owners_review_request_and_leaves_another_persons():
    quiet = pull(files=("src/x.py",), pending_human_reviewers=(OWNER,))
    run = forge(fresh(scope=["src/x.py"]), files=("src/x.py",))
    assert landing_block(cleared(run, quiet), CONFIG) == ""
    asked = replace(quiet, pending_human_reviewers=(OWNER, "ada"))
    assert "ada" in landing_block(cleared(run, asked), CONFIG)
    waived = forge(fresh(scope=["src/x.py"], actions=[rules.WAIVE_REVIEW]), files=("src/x.py",))
    assert landing_block(cleared(waived, asked), CONFIG) == ""


def test_a_typed_approval_is_recorded_as_typed():
    typed = {
        "author": {"login": OWNER},
        "body": "Approved: read it",
        "createdAt": "2026-12-28T11:00:00Z",
    }
    assert cleared(forge(typed)).approval == "typed by octo-owner (comment)"


def test_the_note_on_the_pull_request_carries_the_relay():
    from axiom.extensions.builtins.release.lander.report import build_report
    from axiom.extensions.builtins.release.lander.verdict import verdict_for

    ok = verdict_for(
        build_report([cleared(forge(fresh()))], repo="o/r", config=CONFIG, samples=[1]).to_dict(), 7
    )
    assert ok.state == "lands" and any("relayed from session S1" in line for line in ok.why)
    bad = cleared(forge(fresh(), files=("src/auth/login.py", "docs/x.md")))
    held = verdict_for(build_report([bad], repo="o/r", config=CONFIG, samples=[1]).to_dict(), 7)
    assert held.state == "person" and any("docs/x.md" in line for line in held.why)
