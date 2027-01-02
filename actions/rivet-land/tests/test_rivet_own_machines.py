"""Urgent fixes keep moving when a repository's own machines are down; nothing else does.

Acceptance:
  OM-1 Off without ``own_runner_label``: no read and no write.
  OM-2 Down means a job waited past the limit and none ran or started on a machine. Busy, slow,
       freshly queued or unreadable is not down.
  OM-3 Down: the urgent branch is listed first, then its stuck run is cancelled and started again.
       Ordinary pull requests stay where they are.
  OM-4 A batch built meanwhile holds urgent ones only, and is listed before its push.
  OM-5 A machine that works again, or nothing waiting, ends the exception.
  OM-6 A missing permission is said, with its fix, and nothing is cancelled.
"""

from __future__ import annotations

import re
import sys
from datetime import timedelta
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))
sys.path.insert(0, str(ACTION / "tests"))

import pytest  # noqa: E402
from test_rivet_batch import NOW, SUITE, Hub, R, cfg, one_pass  # noqa: E402
from test_rivet_queue import fail, ok  # noqa: E402

OWN = ["self-hosted", "btl-gcp", "gcp-4"]


def own_job(status="queued", ago=40, labels=OWN, runner=""):
    at = (NOW - timedelta(minutes=ago)).isoformat()
    return {"status": status, "labels": labels, "created_at": at, "started_at": at, "runner": runner}


class Farm(Hub):
    """The hub, with runs on the repository's own machines and its variables."""

    def __init__(self, numbers, *, urgent=(), pending=(), jobs=None, listed=None, may_write=True):
        super().__init__(numbers)
        for n in urgent:
            self.pulls[n]["labels"] = [{"name": "urgent"}]
        for n in pending:
            self.pulls[n]["statusCheckRollup"] = [{
                "__typename": "CheckRun", "name": SUITE, "status": "QUEUED", "conclusion": "",
                "startedAt": NOW.isoformat(), "detailsUrl": f"https://x/actions/runs/{700 + n}/job/1"}]
        self.active = {700 + n: (self.pulls[n]["headRefName"], f"sha{n}", jobs or [own_job()]) for n in pending}
        self.done: dict[int, tuple] = {}
        self.listed, self.may_write, self.did = listed, may_write, []
        self.down_reads = ""

    def __call__(self, args):
        line = " ".join(args)
        if self.down_reads and self.down_reads in line:
            return fail("HTTP 502")
        if m := re.match(rf"api {R}/actions/runs\?status=(\w+)", line):
            rows = {"queued": self.active, "completed": self.done}.get(m[1], {})
            return ok([{"id": i, "branch": b, "sha": s} for i, (b, s, _) in rows.items()])
        if m := re.match(rf"api {R}/actions/runs/(\d+)/jobs", line):
            return ok({**self.active, **self.done}[int(m[1])][2])
        if line.startswith(f"api {R}/actions/variables/CI_HOSTED_REFS"):
            return fail("Not Found (HTTP 404)") if self.listed is None else ok(self.listed + "\n")
        if "/actions/variables" in line:
            if not self.may_write:
                return fail("Resource not accessible by integration (HTTP 403)")
            if "PATCH" in line and self.listed is None:
                return fail("Not Found (HTTP 404)")
            self.listed = next(a for a in args if a.startswith("value=")).removeprefix("value=")
            self.did.append("list")
            return ok()
        if m := re.match(rf"api -X POST {R}/actions/runs/(\d+)/(cancel|rerun)", line):
            self.did.append(f"{m[2]} {m[1]}")
            return ok()
        if line.startswith(f"api -X POST {R}/git/refs") and "rivet-queue" in line:
            self.did.append("push")
        return super().__call__(args)


def own(**over):
    return cfg(own_runner_label="btl-gcp", **over)


def test_om1_off_without_a_label():
    hub = Farm([1], urgent=[1], pending=[1])
    q = one_pass(hub)
    assert not hub.did and not [c for c in hub.calls if "variables" in c] and not q.own.notice()


def test_om3_an_urgent_one_moves_and_an_ordinary_one_waits():
    hub = Farm([1, 2], urgent=[1], pending=[1, 2])
    q = one_pass(hub, config=own())
    assert hub.did == ["list", "cancel 701", "rerun 701"]
    assert hub.listed == f"|{hub.pulls[1]['headRefName']}|"
    assert "40 minutes" in q.own.notice()


def test_om3_without_an_urgent_one_nothing_moves_and_nothing_is_surveyed():
    hub = Farm([1, 2], pending=[1, 2])
    one_pass(hub, config=own())
    assert not hub.did and not [c for c in hub.calls if "runs?status=queued" in c]


@pytest.mark.parametrize("jobs", [
    [own_job(ago=5)],
    [own_job(), own_job("in_progress", ago=90, runner="m1")],
    [own_job(), own_job("completed", ago=3, runner="m1")],
    [own_job(labels=["ubuntu-24.04"])],
])
def test_om2_new_busy_or_somebody_elses_is_not_down(jobs):
    hub = Farm([1], urgent=[1], pending=[1], jobs=jobs)
    one_pass(hub, config=own())
    assert not hub.did


def test_om2_a_job_that_came_and_went_inside_the_window_shows_they_work():
    hub = Farm([1], urgent=[1], pending=[1])
    hub.done = {50: ("x", "y", [own_job("completed", ago=8, runner="m1")])}
    one_pass(hub, config=own())
    assert not hub.did


@pytest.mark.parametrize("broken", ["runs?status=in_progress", "runs/701/jobs"])
def test_om2_what_cannot_be_read_spends_nothing_and_ends_nothing(broken):
    hub = Farm([1], urgent=[1], pending=[1], listed="|other|")
    hub.down_reads = broken
    one_pass(hub, config=own())
    assert not hub.did and hub.listed == "|other|"


def test_om4_a_batch_holds_urgent_ones_only_and_is_listed_before_its_push():
    hub = Farm([1, 2, 3, 4], urgent=[1, 2], pending=[4])
    one_pass(hub, config=own())
    assert hub.members() == {1, 2}
    assert hub.did == ["list", "push"] and hub.branch().removeprefix("heads/") in hub.listed


def test_om4_working_machines_leave_the_batch_as_it_was():
    hub = Farm([1, 2, 3], urgent=[1])
    one_pass(hub, config=own())
    assert hub.members() == {1, 2, 3} and hub.did == ["push"]


def test_om4_a_stuck_batch_with_an_urgent_one_moves():
    hub = Farm([1, 2], urgent=[1])
    one_pass(hub, config=own())
    ref = hub.branch().removeprefix("heads/")
    hub.active = {900: (ref, hub.refs[hub.branch()], [own_job()])}
    hub.did.clear()
    one_pass(hub, config=own())
    assert hub.did == ["list", "cancel 900", "rerun 900"] and hub.listed == f"|{ref}|"


def test_om5_working_machines_end_the_exception():
    hub = Farm([1], listed="|fix/a|")
    one_pass(hub, config=own())
    assert hub.listed == "|" and hub.did == ["list"]


def test_om5_while_they_are_down_it_stays_and_a_run_is_moved_once():
    hub = Farm([1, 2], urgent=[1], pending=[1, 2])
    one_pass(hub, config=own())
    del hub.active[701]
    before = hub.listed
    hub.did.clear()
    one_pass(hub, config=own())
    assert not hub.did and hub.listed == before


def test_om6_a_missing_permission_is_said_and_nothing_is_cancelled():
    hub = Farm([1], urgent=[1], pending=[1], may_write=False)
    q = one_pass(hub, config=own())
    assert not hub.did and "Variables: write" in q.notice()


def test_an_observing_lander_changes_nothing():
    hub = Farm([1], urgent=[1], pending=[1])
    one_pass(hub, config=own(), writes=False)
    assert not hub.did
