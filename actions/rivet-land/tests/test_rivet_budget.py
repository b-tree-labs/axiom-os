"""Landing slows down before the month's CI budget runs out (#2395).

Acceptance:
  BG-1 With no alert issue, an old one, another month's, a stranger's or an unreadable one, nothing changes.
  BG-2 Warn only when past 80% and on course to pass 100%; stop past 97%.
  BG-3 At warn a landing waits for three ready pull requests, or for one that waited 12 hours.
  BG-4 At stop only an urgent pull request lands.
  BG-5 A batch already under test, or passed, is finished in every state.
  BG-6 At warn a branch that is merely behind is not updated.
"""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from rivet_budget import judge  # noqa: E402
from test_rivet_batch import NOW, SUITE, Hub, cfg, one_pass  # noqa: E402
from test_rivet_queue import ok  # noqa: E402

LATE = datetime(2026, 12, 28, 19, 0, tzinfo=UTC)


def issue(spent, limit=700, *, month="2026-12", by="github-actions[bot]", updated=LATE):
    # The first lines of the real issue SoilMetrix's daily check keeps.
    body = (
        f"<!-- ci-budget month={month} band=90 -->\nMonth-to-date GitHub Actions spend for {month} is "
        f"**${spent:,.2f}** of a **${limit:,.2f}** budget (**93%**, alert threshold 80%).\n"
    )
    return {"by": by, "updated": updated.isoformat().replace("+00:00", "Z"), "body": body}


def state(*issues, now=LATE):
    return judge(list(issues), now=now, warn_pct=80, stop_pct=97).state


def test_bg1_anything_unclear_changes_nothing():
    assert state() == "ok"
    assert judge(None, now=LATE, warn_pct=80, stop_pct=97).state == "ok"
    assert state(issue(699, by="someone")) == "ok"
    assert state(issue(699, month="2026-11")) == "ok"
    assert state(issue(699, updated=LATE - timedelta(hours=40))) == "ok"
    assert state({**issue(699), "body": "nearly gone"}) == "ok"
    assert state(issue(699, limit=0)) == "ok"


@pytest.mark.parametrize(("spent", "limit", "day", "want"), [
    (654.30, 700, 28, "warn"),   # the real figure that day: 93% with 90% of the month gone
    (654.30, 750, 28, "ok"),     # the same spend after a raise to $750: 87%, on course to fit
    (560, 700, 30, "ok"),        # 80% near the end of the month fits
    (560, 700, 12, "warn"),
    (1_400, 1_400, 28, "stop"),
    (680, 700, 28, "stop"),
    (300, 700, 3, "ok"),
])
def test_bg2_the_states(spent, limit, day, want):
    now = LATE.replace(day=day)
    assert state(issue(spent, limit, updated=now), now=now) == want


class Tight(Hub):
    """The batch tests' GitHub, with a budget issue and a time each pull request turned green."""

    def __init__(self, numbers, *, spent=600, limit=700, waited=1.0, labels=None, **kw):
        super().__init__(numbers, **kw)
        self.issue = issue(spent, limit, updated=NOW)
        done = (NOW - timedelta(hours=waited)).isoformat().replace("+00:00", "Z")
        for number, row in self.pulls.items():
            row["statusCheckRollup"] = [{**item, "completedAt": done} for item in row["statusCheckRollup"]]
            row["labels"] = [{"name": name} for name in (labels or {}).get(number, ())]

    def __call__(self, args):
        if re.search(r"/issues\?state=open&labels=ci-budget", " ".join(args)):
            return ok([self.issue])
        return super().__call__(args)


def test_bg3_at_warn_two_wait_and_three_start_a_batch():
    two = Tight([1, 2])
    q = one_pass(two)
    assert two.merged == [] and two.pushed == []
    assert "2 of 3 ready, or by 23:00 UTC" in q.said[1] and "label it urgent" in q.said[1]
    three = Tight([1, 2, 3])
    one_pass(three)
    assert three.members() == {1, 2, 3}


def test_bg3_one_that_waited_long_enough_goes_alone():
    hub = Tight([1], waited=13)
    one_pass(hub)
    assert hub.merged == [1]


def test_bg4_at_stop_only_urgent_lands():
    hub = Tight([1, 2, 3, 4], spent=690, waited=40)
    q = one_pass(hub)
    assert hub.merged == [] and hub.pushed == []
    assert "Only urgent" in q.notice() and "$690" in q.notice()
    hub = Tight([1, 2, 3], spent=690, labels={2: ("urgent",)})
    for _ in range(3):
        one_pass(hub)
        hub.finish_suite()
    assert hub.merged == [2]


def test_an_exempt_label_lands_at_stop_without_going_first():
    exempt = cfg(budget_exempt_labels=("rivet-improvement",))
    hub = Tight([1, 2, 3], spent=690, labels={2: ("RIVET-improvement",)})
    for _ in range(3):
        q = one_pass(hub, config=exempt)
        hub.finish_suite()
    assert hub.merged == [2]
    assert not q.urgent(2)
    assert "Only urgent or rivet-improvement pull requests land" in q.notice()
    # A repository that names no such label exempts nothing.
    hub = Tight([1, 2], spent=690, labels={2: ("rivet-improvement",)})
    one_pass(hub)
    assert hub.merged == [] and hub.pushed == []


def test_at_warn_the_others_share_an_urgent_ones_run():
    hub = Tight([1, 2], labels={2: ("Urgent",)})
    one_pass(hub)
    assert hub.members() == {1, 2}


def test_bg5_a_batch_that_was_started_is_finished():
    hub = Tight([1, 2], spent=100)
    one_pass(hub)
    assert hub.members() == {1, 2}
    hub.issue = issue(695, updated=NOW)
    q = one_pass(hub)
    assert "being tested" in q.said[1]
    hub.finish_suite()
    one_pass(hub)
    assert hub.merged == [1, 2]


def test_bg5_the_search_for_a_bad_one_goes_on_and_the_rest_do_not_join():
    hub = Tight([1, 2, 3, 4], spent=100, bad=(2,))
    one_pass(hub)
    hub.finish_suite()
    hub.issue = issue(695, updated=NOW)
    for _ in range(8):
        one_pass(hub)
        hub.finish_suite()
    # 3 and 4 are cleared of blame but never passed: testing them would be a new run.
    assert hub.merged == [1]
    assert "test_x" in hub.pulls[2]["blame"]


def test_bg6_no_branch_is_updated_only_for_being_behind():
    def updates(spent):
        hub = Tight([1], spent=spent, waited=1)
        real = hub.__call__

        class Behind:
            now = hub.now
            land = hub.land
            calls = []

            def __call__(self, args):
                line = " ".join(args)
                self.calls.append(line)
                if "/compare/main..." in line and "base_date" in line:
                    return ok({"behind": 4, "base_date": "2026-12-01T00:00:00Z"})
                return ok() if "update-branch" in line else real(args)

        client = Behind()
        client.calls = []
        one_pass(client)
        return [c for c in client.calls if "update-branch" in c]

    assert len(updates(100)) == 1
    assert updates(600) == []


def test_it_can_be_turned_off():
    hub = Tight([1], spent=699)
    q = one_pass(hub, config=cfg(save_budget=False))
    assert hub.merged == [1] and q.budget.state == "ok" and SUITE


def test_a_daily_cap_that_is_used_up_is_called_todays():
    row = issue(17, 16)
    row["body"] = row["body"].replace("month=2026-12", "month=2026-12 daily=2026-12-28")
    found = judge([row], now=LATE, warn_pct=80, stop_pct=97)
    assert found.state == "stop" and "today's $16" in found.text
