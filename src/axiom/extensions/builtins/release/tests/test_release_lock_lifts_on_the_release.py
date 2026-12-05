# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The release lock lifts when the release it was held for is published (#2577).

The lock said "or on tag" and nothing lifted it on a tag: no workflow ran the lift, and a
workflow's token cannot delete the repository variable that marks the lock. So the lock is
judged, not deleted: a release published after the lock was taken means the lock has done
its job. Every forge call goes through a fake; nothing here touches a network.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from axiom.extensions.builtins.release import release_lock as RL

REPO = "example-org/app"
TAKEN = datetime(2026, 12, 1, 19, 26, tzinfo=UTC)


class Forge:
    """One lock marker and the time of the latest published release."""

    def __init__(self, *, released_at: str | None = None, fails: bool = False) -> None:
        self.released_at = released_at
        self.fails = fails
        self.asked = 0
        self.variable = json.dumps(
            {
                "repo": REPO,
                "reason": "release window",
                "held_by": "@person",
                "taken_at": TAKEN.isoformat(),
                "expires_at": (TAKEN + timedelta(minutes=120)).isoformat(),
            }
        )

    def get_variable(self, repo: str, name: str) -> str | None:
        return self.variable

    def latest_release_at(self, repo: str) -> str | None:
        self.asked += 1
        if self.fails:
            raise RL.ForgeWriteFailed("the forge did not answer")
        return self.released_at


def _held(forge, tmp_path, minutes_after_taking: int = 40):
    return RL.current(tmp_path, REPO, forge, now=TAKEN + timedelta(minutes=minutes_after_taking))


def test_a_release_published_after_the_lock_was_taken_lifts_it(tmp_path):
    forge = Forge(released_at="2026-12-01T20:04:43Z")
    assert _held(forge, tmp_path) is None


def test_an_earlier_release_does_not_lift_a_lock_taken_after_it(tmp_path):
    """Yesterday's release says nothing about today's window."""
    forge = Forge(released_at="2026-11-30T18:27:00Z")
    assert _held(forge, tmp_path) is not None


def test_no_release_at_all_keeps_the_lock(tmp_path):
    assert _held(Forge(released_at=None), tmp_path) is not None


def test_a_forge_that_cannot_answer_keeps_the_lock(tmp_path):
    """Fail safe: not knowing is never a reason to let landings through a release window."""
    assert _held(Forge(fails=True), tmp_path) is not None


def test_an_unreadable_release_time_keeps_the_lock(tmp_path):
    assert _held(Forge(released_at="not a time"), tmp_path) is not None


def test_a_forge_without_the_question_behaves_as_before(tmp_path):
    """Other forges and older fakes do not have to answer; the lock then waits for its timeout."""

    class Plain:
        def get_variable(self, repo: str, name: str) -> str | None:
            return Forge().variable

    assert RL.current(tmp_path, REPO, Plain(), now=TAKEN + timedelta(minutes=40)) is not None


def test_the_forge_is_not_asked_when_no_lock_is_held(tmp_path):
    forge = Forge(released_at="2026-12-01T20:04:43Z")
    forge.variable = None
    assert _held(forge, tmp_path) is None
    assert forge.asked == 0


def test_the_lock_says_what_lifts_it(tmp_path):
    lock = _held(Forge(released_at=None), tmp_path)
    text = RL.render(lock, repo=REPO, now=TAKEN + timedelta(minutes=40))
    assert "when the release is published" in text
    assert "or on tag" not in text


def test_the_github_forge_reads_the_latest_release_time():
    calls = []

    def run(args):
        calls.append(args)
        return '{"published_at": "2026-12-01T20:04:43Z"}'

    assert RL.GhLockForge(REPO, runner=run).latest_release_at(REPO) == "2026-12-01T20:04:43Z"
    assert calls == [["api", f"repos/{REPO}/releases/latest"]]


def test_the_github_forge_reads_no_release_as_none():
    def run(args):
        raise RL.ForgeWriteFailed("HTTP 404")

    assert RL.GhLockForge(REPO, runner=run).latest_release_at(REPO) is None
