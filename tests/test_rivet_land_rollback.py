# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0
"""A lander version that crashes is moved back, and nothing else moves it."""

from __future__ import annotations

import sys
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import rivet_land_rollback as rollback  # noqa: E402
import rivet_land_tag_sync as tags  # noqa: E402

GOOD, BAD = "a" * 40, "b" * 40
AT = "2026-12-25T18:21:30.1234567Z "


def crash(error="AttributeError: 'WaitingRow' object has no attribute 'reason'", file="rivet-land-v1/actions/rivet-land/scripts/rivet_remind.py"):
    return "\n".join(AT + line for line in (
        "Traceback (most recent call last):",
        f'  File "/home/runner/work/_actions/b-tree-labs/axiom-os/{file}", line 2650, in run_land',
        "    notice = quota_notice(rows)",
        f"\x1b[31m{error}\x1b[0m",
        "##[error]Process completed with exit code 1.",
    ))


PROBE = "\n".join(AT + line for line in (
    "Traceback (most recent call last):",
    '  File "/opt/hostedtoolcache/Python/3.12/lib/python3.12/importlib/metadata/__init__.py", line 397, in from_name',
    "    raise PackageNotFoundError(name)",
    "importlib.metadata.PackageNotFoundError: No package metadata was found for axiom-os-lm",
))
HOLD = AT + "##[error]#12 is labeled do-not-merge and has no valid Hold: comment"


def test_a_crash_is_its_error_line_without_numbers():
    assert rollback.crashes(crash()) == {"AttributeError: 'WaitingRow' object has no attribute 'reason'"}
    assert rollback.crashes(crash("KeyError: 41")) == rollback.crashes(crash("KeyError: 7"))


@pytest.mark.parametrize("log", [
    "", HOLD, PROBE, PROBE + "\n" + HOLD,
    crash(file="../../some-other-tool/run.py"),
    crash("RuntimeError: HTTP 502 from api.github.com"),
    crash("urllib.error.URLError: <urlopen error timed out>"),
])
def test_what_is_not_the_actions_own_crash_does_not_count(log):
    assert rollback.crashes(log) == set()


class Runs:
    def __init__(self, after, before=()):
        self.sides = {"after": list(after), "before": list(before)}

    def runs(self, repo, created, limit):
        side = "after" if created.startswith(f"{SINCE:%Y-%m-%dT%H:%M:%SZ}..") else "before"
        return [{"id": (side, n), "html_url": f"https://x/{repo}/{side}/{n}", "conclusion": state}
                for n, (state, _) in enumerate(self.sides[side])]

    def log(self, repo, run_id):
        return self.sides[run_id[0]][run_id[1]][1]


NOW = datetime.now(UTC).replace(microsecond=0)
SINCE = NOW - timedelta(hours=3)
CRASHED = ("failure", crash())


def _main(monkeypatch, runs, *, since=SINCE, live=BAD, move="m"):
    moved, opened = [], []
    monkeypatch.setattr(tags, "previous", lambda api, token: (GOOD, since))
    monkeypatch.setattr(tags, "ref_sha", lambda api, tag, token: live)
    monkeypatch.setattr(tags, "put_ref", lambda api, tag, sha, token: moved.append((tag, sha)))
    monkeypatch.setattr(tags, "_call", lambda url, token=None, method="GET", body=None: opened.append(body) or {"html_url": "u"})
    monkeypatch.setattr(rollback, "Reader", lambda token: runs)
    for name, value in {"GH_TOKEN": "r", "MIRROR_TOKEN": move, "ISSUE_TOKEN": "i",
                        "GITHUB_REPOSITORY": "octo/home", "RIVET_OTHER_TOKEN": ""}.items():
        monkeypatch.setenv(name, value)
    return rollback.main(["x", "octo/mirror", "octo/one"]), moved, opened


def test_three_new_crashes_move_the_tag_back_and_open_an_issue(monkeypatch):
    code, moved, opened = _main(monkeypatch, Runs([CRASHED] * 3, [("success", PROBE)]))
    assert code == 1
    assert moved == [(tags.TAG, GOOD), (tags.REJECTED, BAD)], "the repair first, then the mark"
    assert "WaitingRow" in opened[0]["body"] and "https://x/octo/one/after/2" in opened[0]["body"]


@pytest.mark.parametrize("runs", [
    Runs([CRASHED] * 2),
    Runs([("failure", HOLD)] * 9),
    Runs([("success", crash())] * 9),
    Runs([CRASHED] * 5, [CRASHED]),
    Runs([CRASHED] * 5, [("success", crash())]),
])
def test_too_few_old_or_harmless_failures_leave_the_tag(monkeypatch, runs):
    assert _main(monkeypatch, runs) == (0, [], [])


def test_an_old_change_and_a_tag_already_back_are_not_read(monkeypatch):
    crashed = Runs([CRASHED] * 5)
    assert _main(monkeypatch, crashed, since=NOW - timedelta(days=3)) == (0, [], [])
    assert _main(monkeypatch, crashed, live=GOOD) == (0, [], [])


def test_without_the_mirror_token_it_only_says_so(monkeypatch, capsys):
    assert _main(monkeypatch, Runs([CRASHED] * 3), move="") == (1, [], [])
    assert "should go back" in capsys.readouterr().out


def test_a_repo_that_cannot_be_read_does_not_hide_the_others():
    class Broken:
        def runs(self, *_):
            raise urllib.error.URLError("no")

    seen = rollback.judge(["o/broken", "o/one"], SINCE, NOW,
                          lambda repo: Broken() if repo == "o/broken" else Runs([CRASHED] * 3))
    assert [len(runs) for runs in seen.values()] == [3]


def test_the_log_store_never_gets_the_token():
    asked = rollback.urllib.request.Request("https://api.github.com/x", headers={"Authorization": "Bearer t"})
    sent = rollback._Bare().redirect_request(asked, None, 302, "", {}, "https://logs.example/x")
    assert not sent.has_header("Authorization")


def test_the_hourly_watch_runs_it_with_read_only_tokens():
    jobs = yaml.safe_load((ROOT / ".github/workflows/rivet-lander.yml").read_text())["jobs"]
    steps = {step.get("name"): step for step in jobs["watch-main"]["steps"]}
    assert "rivet_land_rollback.py" in steps["Move RIVET back if its new version crashes"]["run"]
    minted = [step["with"] for step in steps.values() if "create-github-app-token" in step.get("uses", "")]
    assert len(minted) == 2
    for given in minted:
        assert {k: v for k, v in given.items() if k.startswith("permission-")} == {"permission-actions": "read"}
